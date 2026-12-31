"""CsiLcdText.h（液晶の経過時間・SD の行）をファームと同じ C++ のまま PC で確かめる."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HEADER_DIR = ROOT / "firmware" / "shared" / "CsiLcd" / "src"
BUILD_TIMEOUT_SEC = 120
CXX = shutil.which("g++")
LINE_MAX = 28  # CsiLcd.h の CSI_LCD_LINE_LEN [文字]
MB = 1048576  # [byte]
GB = 1024 * MB  # [byte]

pytestmark = pytest.mark.skipif(CXX is None, reason="g++ が無い")

PROGRAM = r"""
#include <stdlib.h>
#include <string.h>
#include "CsiLcdText.h"
using namespace csi_text;

// hms <秒> | sd <付いている> <記録中> <立て直し中> <回数> <理由> <今の量> <全体>
//   <空き> <捨てた行> <カード全体>
int main(int argc, char **argv) {
  char out[64];
  if (argc == 3 && strcmp(argv[1], "hms") == 0) {
    format_hms(out, sizeof(out), strtoul(argv[2], nullptr, 10));
    printf("%s", out);
    return 0;
  }
  if (argc != 12) return 2;
  SdView v;
  v.mounted = atoi(argv[2]) != 0;
  v.recording = atoi(argv[3]) != 0;
  v.recovering = atoi(argv[4]) != 0;
  v.tries = strtoul(argv[5], nullptr, 10);
  v.reason = argv[6];
  v.name = "S0003.csb";
  v.bytes = strtoull(argv[7], nullptr, 10);
  v.total_bytes = strtoull(argv[8], nullptr, 10);
  v.free_bytes = strtoull(argv[9], nullptr, 10);
  v.rows_lost = strtoul(argv[10], nullptr, 10);
  v.card_bytes = strtoull(argv[11], nullptr, 10);
  const bool red = format_sd(out, sizeof(out), v);
  printf("%d|%s", red ? 1 : 0, out);
  return 0;
}
"""


@pytest.fixture(scope="module")
def exe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """確かめる用のプログラムをビルドする."""
    work = tmp_path_factory.mktemp("lcd")
    source = work / "lcd_test.cpp"
    source.write_text(PROGRAM, encoding="utf-8")
    out = work / "lcd_test.exe"
    assert CXX is not None
    subprocess.run([CXX, "-std=c++11", "-Wall", "-Wextra", "-Werror", "-I", str(HEADER_DIR),
                    str(source), "-o", str(out)], check=True, timeout=BUILD_TIMEOUT_SEC)
    return out


def run(exe: Path, *args: object) -> str:
    """1 回呼んで出力を返す."""
    return subprocess.run([str(exe), *map(str, args)], check=True, capture_output=True,
                          encoding="utf-8", timeout=BUILD_TIMEOUT_SEC).stdout


@pytest.mark.parametrize(("sec", "want"), [
    (0, "00:00:00"), (59, "00:00:59"), (754, "00:12:34"), (3600, "01:00:00"),
    (360000, "100:00:00")])
def test_elapsed(exe: Path, sec: int, want: str) -> None:
    """経過時間は時:分:秒。100 時間を超えても崩れない."""
    assert run(exe, "hms", sec) == want


@pytest.mark.parametrize(("args", "want"), [
    ((0, 0, 0, 0, "-", 0, 0, 0, 0, 0), "0|SD none"),
    ((1, 0, 0, 0, "-", 0, 0, 7730941133, 0, 15891378995), "0|SD idle 7.2/14.8GB"),
    ((1, 0, 0, 0, "-", 0, 0, 999 * GB, 0, 1000 * GB), "0|SD idle 999.0/1000.0GB"),
    ((1, 1, 0, 0, "-", 45 * MB, 1260 * MB, 0, 0, 0), "1|S0003 45.0M all 1.23G"),
    ((1, 1, 0, 0, "-", 999 * MB, 999 * MB, 0, 0, 0), "1|S0003 999.0M all 999.0M"),
    ((1, 1, 0, 0, "-", MB, MB, 0, 12, 0), "1|S0003 DROP 12"),
    ((0, 0, 1, 3, "write_failed", 0, 0, 0, 0, 0), "1|SD RETRY 3 write_failed")])
def test_sd_line(exe: Path, args: tuple[object, ...], want: str) -> None:
    """記録中・立て直し中は赤字。どの状態でも 1 行に収まる."""
    got = run(exe, "sd", *args)
    assert got == want
    assert len(got.split("|", 1)[1]) <= LINE_MAX
