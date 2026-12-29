"""csi-node が SD に書く詰めた形式（.csb）を、シリアルと同じ行（CSV と # 行）に戻す.

形は firmware/shared/CsiGroup/src/CsiRecordCore.h（BlockHeader・Row）と揃える。
ファイルは最大 4 KB のブロックの並びで、ブロックの中に CSI の行と # の行が、書かれた順に入っている。

失敗時の挙動: 壊れた所だけを捨てて読み続け、捨てた数を ``Stats`` に数える（例外にしない）。
CSI の行の検査値が合わなければその 1 行、ブロックの見出しが合わなければ次の目印までを捨てる。
目印が 1 つも無いファイルは ValueError。
"""

from __future__ import annotations

import binascii
import re
import struct
import zlib
from collections.abc import Generator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SUFFIX = ".csb"
MAGIC = b"CSIB"
VERSIONS = (1, 2)  # 2 は行に一巡の番号（round）がある
CRC_INIT = 0xFFFF
CRC_LEN = 2  # [byte]
# magic・版・受けた機・中身の長さ・sid・boot・通し番号・電波の設定 7 つ・予備・行数・検査値
_HEADER = struct.Struct("<4sBBHIII7BBHH")
# 種類・送った機・RSSI・雑音・印・rx_us・送った機の boot・連番・（版 2: 一巡の番号）・CSI・検査値
_ROWS = {1: struct.Struct("<BBbbBIII128sH"), 2: struct.Struct("<BBbbBIIII128sH")}
_TEXT_HEAD = struct.Struct("<BH")
REC_ROW = 1
REC_TEXT = 2
FLAG_FIRST_WORD_INVALID = 1
FLAG_SEQ_KNOWN = 2
FLAG_ROUND_KNOWN = 4
BLOCK_MAX = 4096  # [byte]
UNKNOWN_MAC = "02000000ff"  # 機の一覧が読めないときの仮の MAC の先頭（後ろに機番号を付ける）
_TX_LINE = re.compile(r"^# tx id=(\d+) mac=([0-9a-f]{12})")


@dataclass
class Stats:
    """展開の集計."""

    blocks: int = 0
    rows: int = 0
    texts: int = 0
    bad_rows: int = 0  # 検査値の合わない CSI の行（捨てた）
    bad_blocks: int = 0  # 途中から読めなくなったブロック（残りを捨てた）
    missing_blocks: int = 0  # 通し番号の飛び（壊れた・SD に書けなかったブロック）
    skipped_bytes: int = 0  # 目印を探して読み飛ばした量 [byte]
    truncated: bool = False  # 最後のブロックが途中で終わっている（電源が切れた）
    unknown_tx: set[int] = field(default_factory=set)  # 一覧に無い機番号

    @property
    def damaged(self) -> bool:
        """途中に失った所があるか（最後が切れているだけなら False）."""
        return bool(self.bad_rows or self.bad_blocks or self.missing_blocks or self.skipped_bytes)

    def line(self) -> str:
        """記録の最後に残す集計の行."""
        return (f"# csb blocks={self.blocks} rows={self.rows} bad_rows={self.bad_rows} "
                f"bad_blocks={self.bad_blocks} missing_blocks={self.missing_blocks} "
                f"skipped_bytes={self.skipped_bytes} truncated={int(self.truncated)}")


@dataclass(frozen=True)
class _Block:
    start: int  # 中身の位置 [byte]
    length: int
    sid: int
    boot: int
    number: int
    radio: tuple[int, ...]
    version: int


def crc16(data: bytes) -> int:
    """CRC-16/CCITT-FALSE（ファームの csi_rec::crc16 と同じ）."""
    return binascii.crc_hqx(data, CRC_INIT)


def _parse_header(data: bytes, pos: int) -> _Block | None:
    """位置 pos にあるブロックの見出しを読む（目印・検査値が合わなければ None）."""
    raw = data[pos:pos + _HEADER.size]
    if len(raw) < _HEADER.size or raw[:4] != MAGIC:
        return None
    f = _HEADER.unpack(raw)
    if f[-1] != crc16(raw[:-CRC_LEN]) or f[1] not in VERSIONS or f[3] > BLOCK_MAX - _HEADER.size:
        return None
    return _Block(start=pos + _HEADER.size, length=f[3], sid=f[4], boot=f[5], number=f[6],
                  radio=f[7:14], version=f[1])


def _format_row(fields: tuple[Any, ...], radio: tuple[int, ...], mac: str) -> str:
    """CSI の 1 行を、シリアルと同じ文字にする."""
    _, _, rssi, noise, flags, rx_us, boot, seq, *turn, csi, _ = fields
    known = bool(flags & FLAG_SEQ_KNOWN)
    # 版 1 には一巡の番号が無いので、もとのとおり format=3 の行にする
    extra = "" if not turn else (f"{boot if known else -1},"
                                 f"{turn[0] if flags & FLAG_ROUND_KNOWN else -1},")
    channel, secondary, sig_mode, mcs, cwb, stbc, sgi = radio
    body = (f"CSI,{rx_us},{mac},{seq if known else -1},{extra}{rssi},{noise},{channel},"
            f"{secondary},{sig_mode},{mcs},{cwb},{stbc},{sgi},{flags & FLAG_FIRST_WORD_INVALID},"
            f"htltf,{len(csi)},{csi.hex()}")
    return f"{body}*{zlib.crc32(body.encode('ascii')):08x}"


def lines(data: bytes, stats: Stats | None = None) -> Iterator[str]:
    """詰めた形式の中身を、書かれた順の行（改行なし）に戻す.

    Args:
        data: ファイルの中身。
        stats: 集計の書き先（None なら捨てる）。

    Yields:
        CSI の行・# の行。

    Raises:
        ValueError: ブロックが 1 つも無い（詰めた形式ではない）。
    """
    st = stats if stats is not None else Stats()
    macs: dict[int, str] = {}
    pos = 0
    expected: tuple[int, int] | None = None  # (起動回数, 次の通し番号)
    while pos < len(data):
        block = _parse_header(data, pos)
        if block is None:
            nxt = data.find(MAGIC, pos + 1)
            if nxt < 0 and st.blocks and data[pos:pos + len(MAGIC)] == MAGIC \
                    and len(data) - pos < _HEADER.size:
                st.truncated = True  # 見出しの途中で切れた最後のブロック
                break
            end = nxt if nxt >= 0 else len(data)
            st.skipped_bytes += end - pos
            pos = end
            continue
        if expected is not None and block.boot == expected[0] and block.number > expected[1]:
            st.missing_blocks += block.number - expected[1]
        expected = (block.boot, block.number + 1)
        st.blocks += 1
        end = block.start + block.length
        truncated = end > len(data)
        good = yield from _records(data, block, min(end, len(data)), macs, st)
        if truncated:
            st.truncated = True
        elif not good:
            st.bad_blocks += 1
        pos = end
    if st.blocks == 0:
        raise ValueError("詰めた形式（.csb）のブロックがありません")


def _records(data: bytes, block: _Block, end: int, macs: dict[int, str],
             st: Stats) -> Generator[str, None, bool]:
    """1 ブロックの中の行を返す。最後まで読めたら True（読めなければ残りを捨てて False）."""
    pos = block.start
    row = _ROWS[block.version]
    while pos < end:
        kind = data[pos]
        if kind == REC_ROW:
            raw = data[pos:min(pos + row.size, end)]
            if len(raw) < row.size:
                return False
            pos += row.size
            fields = row.unpack(raw)
            if fields[-1] != crc16(raw[:-CRC_LEN]):
                st.bad_rows += 1
                continue
            tx = fields[1]
            if tx not in macs:
                st.unknown_tx.add(tx)
            st.rows += 1
            yield _format_row(fields, block.radio, macs.get(tx, f"{UNKNOWN_MAC}{tx:02x}"))
        elif kind == REC_TEXT:
            head = data[pos:pos + _TEXT_HEAD.size]
            if len(head) < _TEXT_HEAD.size:
                return False
            stop = pos + _TEXT_HEAD.size + _TEXT_HEAD.unpack(head)[1]
            if stop + CRC_LEN > end or \
                    int.from_bytes(data[stop:stop + CRC_LEN], "little") != crc16(data[pos:stop]):
                return False  # 長さが信用できないので、このブロックの残りは捨てる
            text = data[pos + _TEXT_HEAD.size:stop].decode("ascii", errors="replace")
            pos = stop + CRC_LEN
            st.texts += 1
            if m := _TX_LINE.match(text):
                macs[int(m.group(1))] = m.group(2)
            yield text
        else:
            return False
    return True


def unpack_file(src: Path, dest: Path) -> Stats:
    """.csb を CSV に戻して書く（最後に集計の行 ``# csb …`` を足す）.

    Args:
        src: 詰めた形式のファイル。
        dest: 書き出す CSV（上書きする）。

    Returns:
        集計。

    Raises:
        ValueError: 詰めた形式ではない。
        OSError: 読み書きの失敗。
    """
    st = Stats()
    with dest.open("w", encoding="ascii", errors="replace", newline="\n") as out:
        for line in lines(src.read_bytes(), st):
            out.write(line + "\n")
        out.write(st.line() + "\n")
    return st
