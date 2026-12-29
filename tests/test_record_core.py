"""CsiRecordCore.h（記録の状態・詰めた形式・受信の一覧）と、PC 側の読み手（packed・reception）.

ファームと同じ C++ を PC の g++ でビルドして .csb を作らせ、Python で読み戻して確かめる。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from csikit import io, packed, reception

ROOT = Path(__file__).resolve().parent.parent
HEADER_DIR = ROOT / "firmware" / "shared" / "CsiGroup" / "src"
BUILD_TIMEOUT_SEC = 120
CXX = shutil.which("g++")
M2, M3 = "020000000002", "020000000003"
N_ROWS = 100

pytestmark = pytest.mark.skipif(CXX is None, reason="g++ が無い")

PROGRAM = r"""
#include <stdio.h>
#include <stdlib.h>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif
#include "CsiRecordCore.h"
using namespace csi_rec;

static BlockBuilder b;
static void emit() {
  const size_t n = b.finish();
  fwrite(b.data(), 1, n, stdout);
  b.clear();
}
static void text(const char *s) {
  if (!b.add_text(s, strlen(s))) { emit(); b.add_text(s, strlen(s)); }
}
static uint32_t arg(char **argv, int i) { return strtoul(argv[i], nullptr, 10); }

// newer <epoch> <by> <epoch> <by> | pack <行数> | window <連番>...
int main(int argc, char **argv) {
#ifdef _WIN32
  _setmode(_fileno(stdout), _O_BINARY);  // 改行の変換で .csb が壊れないように
#endif
  if (strcmp(argv[1], "newer") == 0) {
    RecState x, y;
    x.epoch = arg(argv, 2); x.by = arg(argv, 3); y.epoch = arg(argv, 4); y.by = arg(argv, 5);
    printf("%d", newer(x, y));
  } else if (strcmp(argv[1], "window") == 0) {
    RxWindow w, done;
    for (int i = 2; i < argc; i++) {
      if (!window_add(w, 7, arg(argv, i), &done)) continue;
      printf("%lu:%u ", (unsigned long)done.base, done.n);
    }
    printf("%lu:%u:%02x%02x", (unsigned long)w.base, w.n, w.bits[0], w.bits[1]);
  } else {
    b.begin(0x7f3a91c2, 1799980003, 1);
    text("# tx id=2 mac=020000000002 name=N2 primary=1");
    text("# tx id=3 mac=020000000003 name=N3");
    for (uint32_t i = 0; i < arg(argv, 2); i++) {
      Row r = {};
      r.tx = 2 + i % 2;
      r.rssi_dbm = -40;
      r.noise_floor_dbm = -96;
      r.flags = i == 5 ? 0 : i == 6 ? FLAG_SEQ_KNOWN : FLAG_SEQ_KNOWN | FLAG_ROUND_KNOWN;
      r.rx_us = 1000 + 10000 * i;
      r.tx_boot = 9;
      r.seq = i;
      r.round = 70000 + i;
      for (size_t k = 0; k < ROW_CSI_BYTES; k++) r.csi[k] = static_cast<int8_t>(i + k);
      const Radio radio = {static_cast<uint8_t>(i < 50 ? 11 : 6), 0, 1, 0, 0, 0, 0};
      if (!b.add_row(r, radio)) { emit(); b.add_row(r, radio); }
      if (i % 10 == 9) text("# stats dropped=0");
    }
    emit();
  }
  return 0;
}
"""


@pytest.fixture(scope="module")
def core(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """確かめる用のプログラムをビルドする."""
    work = tmp_path_factory.mktemp("record")
    source = work / "record_test.cpp"
    source.write_text(PROGRAM, encoding="utf-8")
    exe = work / "record_test.exe"
    assert CXX is not None
    subprocess.run([CXX, "-std=c++11", "-Wall", "-Wextra", "-Werror", "-I", str(HEADER_DIR),
                    str(source), "-o", str(exe)], check=True, timeout=BUILD_TIMEOUT_SEC)
    return exe


def run(exe: Path, *args: object) -> bytes:
    """1 回呼んで出力を返す."""
    return subprocess.run([str(exe), *map(str, args)], check=True, capture_output=True,
                          timeout=BUILD_TIMEOUT_SEC).stdout


@pytest.fixture(scope="module")
def blob(core: Path) -> bytes:
    """ファームの部品で作った .csb（100 行）."""
    return run(core, "pack", N_ROWS)


@pytest.mark.parametrize(("a", "b", "want"), [
    ((2, 1), (1, 1), b"1"), ((1, 1), (2, 1), b"0"), ((3, 1), (3, 2), b"1"),
    ((3, 2), (3, 1), b"0"), ((3, 2), (3, 2), b"0"), ((0, 1), (0, 0), b"0")])
def test_newer_state_wins(core: Path, a: tuple[int, int], b: tuple[int, int], want: bytes) -> None:
    """番号（epoch）の大きい方、同じなら機番号の小さい方を採る。古い停止を流し直しても採らない."""
    assert run(core, "newer", *a, *b) == want


def test_window_closes_at_multiples_of_128(core: Path) -> None:
    """一覧は 128 発ごとに区切り、飛んだ番号のビットは立てない."""
    assert run(core, "window", 0, 1, 3, 127, 128, 137) == b"0:4 128:2:0102"


def test_unpack_gives_serial_lines(blob: bytes) -> None:
    """展開した行は format=4 としてそのまま読め、順番も値も元と同じ."""
    st = packed.Stats()
    got = list(packed.lines(blob, st))
    assert got[0].startswith("# tx id=2") and not st.damaged and not st.truncated
    rows = [io.parse_rx_line(x) for x in got if x.startswith("CSI,")]
    assert len(rows) == st.rows == N_ROWS
    assert [r.seq for r in rows] == [io.SEQ_UNKNOWN if i == 5 else i for i in range(N_ROWS)]
    assert rows[1].tx == io.colon_mac(M3) and rows[1].rssi_dbm == -40
    assert (rows[49].channel, rows[50].channel) == (11, 6)
    assert rows[3].raw[0] == 3 and rows[3].rx_us == 31000
    assert [(r.tx_boot, r.round) for r in rows[4:8]] == [
        (9, 70004), (None, io.ROUND_UNKNOWN), (9, io.ROUND_UNKNOWN), (9, 70007)]


def test_version_1_blocks_still_unpack() -> None:
    """一巡の番号の無い版（段階 3-1 まで）の .csb も、もとのとおり format=3 の行に戻る."""
    row = packed._ROWS[1].pack(packed.REC_ROW, 2, -40, -96, packed.FLAG_SEQ_KNOWN, 1000, 9, 7,
                               bytes(128), 0)[:-packed.CRC_LEN]
    row += packed.crc16(row).to_bytes(2, "little")
    head = packed._HEADER.pack(packed.MAGIC, 1, 1, len(row), 1, 9, 0, 11, 0, 1, 0, 0, 0, 0, 0, 1,
                               0)[:-packed.CRC_LEN]
    line, = packed.lines(head + packed.crc16(head).to_bytes(2, "little") + row)
    assert line.count(",") == io.RX_N_FIELDS_V3 - 1
    rec = io.parse_rx_line(line)
    assert (rec.seq, rec.tx_boot, rec.round) == (7, None, io.ROUND_UNKNOWN)


def test_broken_row_loses_only_that_row(blob: bytes) -> None:
    """CSI の 1 バイトが壊れたら、その 1 行だけを捨てる."""
    pos = blob.index(bytes(range(20, 60)))  # 20 行目の CSI の中
    st = packed.Stats()
    list(packed.lines(blob[:pos] + b"\xff" + blob[pos + 1:], st))
    assert (st.rows, st.bad_rows, st.bad_blocks) == (N_ROWS - 1, 1, 0) and st.damaged


def test_broken_header_resumes_at_next_block(blob: bytes) -> None:
    """ブロックの見出しが壊れても、次のブロックから読み直す."""
    second = blob.index(packed.MAGIC, 1)
    st = packed.Stats()
    list(packed.lines(blob[:second] + b"XXXX" + blob[second + 4:], st))
    assert st.missing_blocks == 1 and st.skipped_bytes > 0 and 0 < st.rows < N_ROWS


def test_truncated_tail_is_not_damage(blob: bytes) -> None:
    """電源が切れて最後が途中なら、読めた所までを使う."""
    st = packed.Stats()
    rows = [x for x in packed.lines(blob[:-300], st) if x.startswith("CSI,")]
    assert st.truncated and not st.damaged and N_ROWS - 5 < len(rows) < N_ROWS


def test_not_a_packed_file(tmp_path: Path) -> None:
    """詰めた形式でなければ断る."""
    with pytest.raises(ValueError, match="ブロックがありません"):
        list(packed.lines(b"CSI,1,2,3\n"))


def rxlist(node: int, seqs: set[int], boot: int = 9) -> list[str]:
    """受信の一覧の行."""
    out = []
    for base in sorted({s - s % 128 for s in seqs}):
        bits = sum(1 << (s - base) for s in seqs if base <= s < base + 128)
        out.append(f"# rxlist node={node} boot={boot} base={base} "
                   f"bits={bits.to_bytes(16, 'little').hex()}")
    return out


def record(rows: list[int], heard: set[int], *, step: int = 1, extra: list[str] | None = None
           ) -> list[str]:
    """照合に使う小さな記録."""
    return [f"# tx id=2 mac={M2} name=N2", f"# mesh session sid=1 usb_step=4 sd_step={step}",
            *(f"CSI,0,{M2},{s},-40" for s in rows), *rxlist(2, heard), *(extra or [])]


def test_audit_classifies_every_number() -> None:
    """無い行を、届かなかった・省いた・失った に分ける。端は数えない."""
    heard = set(range(100, 300)) - {150, 151}
    rows = [s for s in range(110, 290) if s % 2 == 0 and s not in (150, 200)]
    p = reception.audit(record(rows, heard, step=2)).paths[0]
    assert (p.tx, p.missed, p.lost, p.unlisted) == (2, 2, 1, 0)
    assert p.skipped == sum(1 for s in range(110, 288) if s % 2 and s != 151)
    assert p.sent == 288 - 110 + 1


def test_audit_uses_round_for_skipped_rows() -> None:
    """一巡の番号があれば、省く段は番号で決まる（連番の偶奇とずれていてもよい）."""
    heard = set(range(100, 200))
    tail = ",11,0,1,0,0,0,0,0,htltf,128,00*0"
    rows = [f"CSI,0,{M2},{s},9,{s + 51},-40,-96{tail}" for s in range(101, 200, 2) if s != 151]
    lines = record([], heard, step=2)
    p = reception.audit([*lines[:2], *rows, *lines[2:]]).paths[0]
    assert (p.stored, p.lost, p.missed) == (49, 1, 0) and p.skipped == 49


def test_audit_explains_losses_by_counters() -> None:
    """記録の中の計数が増えた分は説明がつき、残りだけが unexplained になる."""
    rows = [s for s in range(50) if s not in (10, 11, 12)]
    stat = "# stats dropped={} seq_unmatched=0"
    a = reception.audit(record(rows, set(range(50)), extra=[stat.format(5), stat.format(7)]))
    assert a.lost == 3 and a.counted_drops["queue"] == 2 and a.unexplained == 1


def test_audit_handles_sender_restart() -> None:
    """送った機が再起動して連番が 0 に戻っても、起動ごとに分けて数える."""
    lines = record([500, 501, 0, 1, 3], {500, 501})[:-1] + rxlist(2, {500, 501}, 9)
    p = reception.audit([*lines, *rxlist(2, {0, 1, 3}, 10)]).paths[0]
    assert (p.boots, p.stored, p.missed, p.lost, p.unlisted) == (2, 5, 1, 0, 0)


def test_audit_needs_the_list() -> None:
    """一覧の無い記録は断る."""
    with pytest.raises(ValueError, match="rxlist"):
        reception.audit(["CSI,0,020000000002,1,-40"])


def test_audit_of_usb_capture() -> None:
    """USB の記録は、壊れて捨てた行を説明に数え、一覧の付く前の端は数えない."""
    lines = record(list(range(10, 60)), set(range(50)) - {20})
    lines = ["# capture start=2027-01-01T00:00:00 port=p0", *lines,
             "# rxlist node=2 boot=9 base=zz", "# summary bad_crc=1"]
    lines.remove(f"CSI,0,{M2},30,-40")
    a = reception.audit([x.replace("usb_step=4", "usb_step=1") for x in lines])
    assert (a.paths[0].lost, a.paths[0].unlisted, a.unexplained) == (1, 1, 1)


def test_audit_of_usb_with_broken_list_line() -> None:
    """USB で一覧の行が壊れたら、その区切りの行すべてを壊れた 1 行で説明する。SD では差のまま."""
    rows = record(list(range(300)), set(range(300)))
    rows = [x for x in rows if not (x.startswith("# rxlist") and " base=128 " in x)]
    usb = ["# capture start=2027-01-01T00:00:00 port=p0", *rows]
    assert reception.audit([*usb, "# summary bad_crc=0 other=1"]).unexplained == 0
    assert reception.audit([*usb, "# summary bad_crc=0 other=0"]).unexplained == 1
    assert reception.audit(rows).unexplained == 128


def test_audit_of_usb_with_rows_lost_in_a_burst() -> None:
    """USB の転送が止まって続けて消えた行は、基板が書き出した数との差で説明する."""
    stat = "# stats dropped=0 seq_unmatched=0 written={}"
    rows = record([s for s in range(100) if not 40 <= s < 49], set(range(100)))
    rows = [x.replace("usb_step=4", "usb_step=1") for x in rows]
    usb = ["# capture start=2027-01-01T00:00:00 port=p0", *rows[:2], stat.format(1000), *rows[2:]]
    a = reception.audit([*usb, stat.format(1100), "# summary bad_crc=1"])
    assert a.lost == 9 and a.counted_drops[reception.USB_ROWS] == 9 and a.unexplained == 0
    assert reception.audit([*usb, stat.format(1091), "# summary bad_crc=1"]).unexplained == 8


def test_audit_separates_interruption() -> None:
    """SD の立て直しの間に失った行と一覧は、説明のつかない差に入れない."""
    lines = [*record(list(range(200)), set(range(128))),  # 128〜 の一覧は失われた
             "# mesh session sid=1 source=recover usb_step=1 sd_step=1",
             *(f"CSI,0,{M2},{s},-40" for s in range(260, 400)),
             *rxlist(2, set(range(260, 400)))]
    p = reception.audit(lines).paths[0]
    assert (p.stored, p.gap, p.lost, p.unlisted) == (340, 60 - 4, 0, 0) and p.missed == 4


def test_session_key_joins_split_files(tmp_path: Path) -> None:
    """SD の記録は sid と機番号でまとまり、USB の記録はファイルごと."""
    a, b, usb = tmp_path / "a.csv", tmp_path / "b.csv", tmp_path / "u.csv"
    for p, head in ((a, "# capture start=x"), (b, "# x"), (usb, "# capture start=x port=p0")):
        p.write_text(f"{head}\n# mesh session sid=7f3a91c2 gid=9c41 node=3 mac={M3}\n",
                     encoding="utf-8")
    assert reception.session_key(a) == reception.session_key(b) == ("7f3a91c2", "3")
    assert reception.session_key(usb) == (str(usb),)
