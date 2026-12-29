"""CsiClockCore.h（全機共通の時計の決まり）を、ずれと遅れのある数台の模擬で確かめる.

ファームと同じ C++ を PC の g++ でビルドし、起動の順番・圏外・基準の機の再起動を起こして、
全機の時計の差の最大値を見る。電波の遅れと合図の処理の遅れは乱数（毎回同じ種）で入れる。
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
from pathlib import Path

import pytest

HEADER_DIR = Path(__file__).resolve().parent.parent / "firmware" / "shared" / "CsiGroup" / "src"
BUILD_TIMEOUT_SEC = 120
CXX = shutil.which("g++")
GOAL_US = 500  # ADR 0010 の目標

pytestmark = pytest.mark.skipif(CXX is None, reason="g++ が無い")

PROGRAM = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "CsiClockCore.h"
using namespace csi_clock;

struct Node {
  MeshClock c;
  double ppm;
  int64_t boot;        // 起動した真の時刻 [us]
  int64_t away_from, away_to;
  int64_t done = -1;   // 前の 1 発を送り終えた時刻（共通の時計）
  int64_t got[8] = {}; // 相手ごとの、前の 1 発を受けた時刻（この機の時刻）
  bool have[8] = {};
  bool rec = false;
  int events[6] = {};
  int64_t local(int64_t t) const { return (int64_t)((t - boot) * (1.0 + ppm * 1e-6)); }
  bool on(int64_t t) const { return t >= boot && !(t >= away_from && t < away_to); }
};
// 環境変数 SIM_CUT_MS から SIM_JOIN_MS まで、1 番と 2 番の間だけ届かない
static int64_t cut_from = INT64_MAX, cut_to = INT64_MAX;
static bool cut(int i, int k, int64_t t) {
  return i + k == 1 && t >= cut_from && t < cut_to;
}
static int noise(int max) { return rand() % (max + 1); }
static void count(Node &n, Event e) { n.events[(int)e]++; }

// 引数: <秒> <比べ始める秒> <全機が記録中か> {<起動 ms> <圏外の始 ms> <終 ms> <再起動 ms か 0>}...
int main(int argc, char **argv) {
  if (strcmp(argv[1], "slot") == 0) {  // slot <rank> <count> <時刻> <最後の番号>
    const int64_t slot = slot_offset(atoi(argv[2]), atoi(argv[3]));
    const int64_t r = next_round(atoll(argv[4]), slot, atoll(argv[5]));
    printf("%lld %lld", (long long)slot, (long long)r);
    return 0;
  }
  if (strcmp(argv[1], "ts") == 0) {  // 遅れ 0〜 us の差を 1 秒ずつ足し、換算値を並べる
    TimestampOffset ts;
    for (int i = 2; i < argc; i++) {
      ts.add(1000000 + atoi(argv[i]));
      ts.tick();
      printf("%ld ", (long)ts.value() - 1000000);
    }
    return 0;
  }
  const int64_t end = atoll(argv[1]) * 1000000, from = atoll(argv[2]) * 1000000;
  const bool rec = atoi(argv[3]) != 0;
  const int n = (argc - 4) / 4;
  static Node v[8];
  static int64_t reboot[8];
  if (getenv("SIM_CUT_MS")) cut_from = atoll(getenv("SIM_CUT_MS")) * 1000;
  if (getenv("SIM_JOIN_MS")) cut_to = atoll(getenv("SIM_JOIN_MS")) * 1000;
  srand(getenv("SIM_SEED") ? atoi(getenv("SIM_SEED")) : 7);
  for (int i = 0; i < n; i++) {
    char **a = argv + 4 + 4 * i;
    v[i].ppm = 12.0 * i - 15.0;
    v[i].boot = atoll(a[0]) * 1000;
    v[i].away_from = atoll(a[1]) * 1000;
    v[i].away_to = atoll(a[2]) * 1000;
    reboot[i] = atoll(a[3]) * 1000;
    v[i].rec = rec;
    v[i].c.begin(i + 1, 0);
  }
  int64_t worst = 0;
  long back = 0;
  int64_t last[8] = {};
  for (int64_t t = 0; t < end; t += 1000) {
    for (int i = 0; i < n; i++) {
      Node &a = v[i];
      if (reboot[i] != 0 && t == reboot[i]) {  // 2 秒後に戻る
        a.c = MeshClock();
        a.c.begin(i + 1, 0);
        a.boot = t + 2000000;
        a.done = -1;
        for (bool &h : a.have) h = false;
        last[i] = 0;
      }
      if (t < a.boot) continue;
      count(a, a.c.poll(a.local(t), 1000 + i));
      if (!a.on(t)) continue;
      const int64_t ms = t / 1000;
      if (ms % 1000 == 37 * i) {  // 1 秒ごとの合図。作ってから届くまで最大 4 ms
        const Beacon b = a.c.beacon(a.local(t), a.rec);
        const int64_t at = t + 300 + noise(4000);
        for (int k = 0; k < n; k++) {
          if (k != i && v[k].on(t) && !cut(i, k, t)) {
            count(v[k], v[k].c.hello(i + 1, b, v[k].local(at), v[k].rec));
          }
        }
      }
      if (ms % 10 == 3 * i && a.c.ready()) {  // CSI 用の電波。送り終えの検知はたまに大きく遅れる
        const int64_t air = t + noise(900);
        for (int k = 0; k < n; k++) {
          Node &b = v[k];
          if (k == i || !b.on(t) || cut(i, k, t) || rand() % 100 < 5) {
            b.have[i] = false;
            continue;
          }
          if (b.have[i] && a.done >= 0) {
            b.c.sample(i + 1, a.c.clock(), a.c.shown_hop(), a.done,
                       b.got[i]);
          }
          b.got[i] = b.local(air);
          b.have[i] = true;
        }
        a.done = a.c.mesh(a.local(air + noise(30) + (rand() % 20 == 0 ? noise(600) : 0)));
      }
    }
    if (t < from) continue;
    int64_t lo = INT64_MAX, hi = INT64_MIN;
    uint32_t clock = 0;
    for (int i = 0; i < n; i++) {
      if (t < v[i].boot || !v[i].c.locked()) continue;
      const int64_t m = v[i].c.mesh(v[i].local(t));
      if (last[i] != 0 && m < last[i]) back++;
      last[i] = m;
      if (clock != 0 && clock != v[i].c.clock()) { printf("split"); return 0; }
      clock = v[i].c.clock();
      if (m < lo) lo = m;
      if (m > hi) hi = m;
    }
    if (hi - lo > worst) worst = hi - lo;
  }
  int refs = 0;
  for (int i = 0; i < n; i++) refs += v[i].c.hop() == 0;
  printf("%lld %d %u %ld", (long long)worst, refs, v[0].c.clock() & 0xFF, back);
  for (int i = 0; i < n; i++) {
    printf(" %d:%d", v[i].events[(int)Event::TAKEOVER], v[i].events[(int)Event::STEP]);
  }
  return 0;
}
"""


@pytest.fixture(scope="module")
def sim(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """模擬のプログラムをビルドする."""
    work = tmp_path_factory.mktemp("clock")
    source = work / "clock_test.cpp"
    source.write_text(PROGRAM, encoding="utf-8")
    exe = work / "clock_test.exe"
    assert CXX is not None
    subprocess.run([CXX, "-std=c++11", "-Wall", "-Wextra", "-Werror", "-I", str(HEADER_DIR),
                    str(source), "-o", str(exe)], check=True, timeout=BUILD_TIMEOUT_SEC)
    return exe


def run(exe: Path, sec: int, start: int, rec: bool,
        *nodes: tuple[int, int, int, int]) -> list[str]:
    """動かして [時計の差の最大 us, 基準の機の数, 時計を始めた機, 時刻が戻った回数, …] を返す."""
    args = [str(x) for x in (sec, start, int(rec), *(v for n in nodes for v in n))]
    return subprocess.run([str(exe), *args], check=True, capture_output=True, encoding="utf-8",
                          timeout=BUILD_TIMEOUT_SEC).stdout.split()


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
@pytest.mark.parametrize("gap_ms", [0, 700, 4000])
def test_any_boot_order_gives_one_clock(sim: Path, order: tuple[int, ...], gap_ms: int) -> None:
    """どの順で電源を入れても 1 つの時計に揃い、差が目標に収まる."""
    out = run(sim, 40, 20, False, *((1 + k * gap_ms, 0, 0, 0) for k in order))
    assert int(out[0]) < GOAL_US and out[1] == "1"
    assert int(out[2]) == (order.index(0) + 1 if gap_ms == 4000 else int(out[2]))


def test_reference_restarts_while_recording(sim: Path) -> None:
    """記録中に基準の機が再起動しても、残りが時計を引き継ぎ、戻った機も同じ時計に入る."""
    out = run(sim, 90, 15, True, (1, 0, 0, 40_000), (4000, 0, 0, 0), (8000, 0, 0, 0))
    assert out[0] != "split" and int(out[0]) < GOAL_US and out[1] == "1"


def test_returning_node_does_not_disturb_the_others(sim: Path) -> None:
    """基準の機がいつ再起動しても、合わせ終えていない機に引きずられない（実機で 0.63 ms）."""
    worst = []
    for k in range(60):
        nodes = ((1, 0, 0, 30_000 + 37 * k), (4000, 0, 0, 0), (8000, 0, 0, 0))
        args = [str(x) for x in (50, 20, 1, *(v for n in nodes for v in n))]
        out = subprocess.run([str(sim), *args], check=True, capture_output=True, encoding="utf-8",
                             env={**os.environ, "SIM_SEED": str(k)},
                             timeout=BUILD_TIMEOUT_SEC).stdout.split()
        assert out[0] != "split" and out[1] == "1"
        worst.append(int(out[0]))
    assert max(worst) < GOAL_US, sorted(worst)[-5:]


@pytest.mark.parametrize(("sec", "extra", "reboot"), [
    (660, {}, 0), (200, {"SIM_JOIN_MS": "90000"}, 0), (200, {}, 100_000)])
def test_reference_heard_only_through_another_node(sim: Path, sec: int, extra: dict[str, str],
                                                   reboot: int) -> None:
    """基準の機が届かなくなっても、届く機を経て合わせ続ける（実機で持ち出したとき、自分が基準になった）.

    途中で直接届くようになっても、基準の機が再起動しても、時計は 1 つで基準は 1 台。
    """
    for k in range(20):
        nodes = ((1, 0, 0, reboot), (4000, 0, 0, 0), (8000, 0, 0, 0))
        args = [str(x) for x in (sec, 30, 1, *(v for n in nodes for v in n))]
        out = subprocess.run([str(sim), *args], check=True, capture_output=True, encoding="utf-8",
                             env={**os.environ, "SIM_SEED": str(k), "SIM_CUT_MS": "60000", **extra},
                             timeout=BUILD_TIMEOUT_SEC).stdout.split()
        assert out[0] != "split" and int(out[0]) < GOAL_US and out[1] == "1", (k, out)
        if reboot == 0:
            assert all(x == "0:0" for x in out[4:]), (k, out)


def test_reference_out_of_range_for_ten_seconds(sim: Path) -> None:
    """基準の機が 10 秒間 圏外に出ても、戻れば同じ時計に揃う（時計は大きく飛ばない）."""
    out = run(sim, 90, 60, True, (1, 40_000, 50_000, 0), (4000, 0, 0, 0), (8000, 0, 0, 0))
    assert int(out[0]) < GOAL_US and out[1] == "1"
    assert all(x.endswith(":0") for x in out[4:])


@pytest.mark.parametrize(("args", "want"), [
    ((0, 3, 0, -1), "0 1"), ((1, 3, 0, -1), "3333 0"), ((1, 3, 3333, 0), "3333 1"),
    ((2, 3, 26_000, 1), "6666 2"), ((2, 3, 26_000, 5), "6666 6"), ((15, 16, 0, -1), "9375 0")])
def test_each_node_has_its_own_turn(sim: Path, args: tuple[int, ...], want: str) -> None:
    """機ごとに送る時刻がずれ、同じ番号では二度と送らない."""
    out = subprocess.run([str(sim), "slot", *map(str, args)], check=True, capture_output=True,
                         encoding="utf-8", timeout=BUILD_TIMEOUT_SEC).stdout
    assert out == want


def test_timestamp_offset_ignores_late_seconds(sim: Path) -> None:
    """遅れの大きい 1 秒があっても換算値は動かず、無線の時計が数え直したら追いかける."""
    delays = [40, 20, 300, 90, 25, 90_000, 90_010]
    out = subprocess.run([str(sim), "ts", *map(str, delays)], check=True, capture_output=True,
                         encoding="utf-8", timeout=BUILD_TIMEOUT_SEC).stdout.split()
    assert [int(x) for x in out] == [40, 20, 20, 20, 20, 90_000, 90_000]


def test_two_nodes_are_enough(sim: Path) -> None:
    """2 台だけでも揃う."""
    out = run(sim, 40, 15, False, (1, 0, 0, 0), (900, 0, 0, 0))
    assert int(out[0]) < GOAL_US and out[1] == "1"


def test_separate_groups_do_not_merge_while_recording(sim: Path) -> None:
    """別々に始まった時計は、記録中には 1 つにしない。記録中でなければ、先に始まった方に揃う."""
    nodes = ((1, 0, 0, 0), (1, 1, 20_000, 0))
    assert run(sim, 40, 25, True, *nodes) == ["split"]
    assert run(sim, 40, 30, False, *nodes)[0] != "split"
