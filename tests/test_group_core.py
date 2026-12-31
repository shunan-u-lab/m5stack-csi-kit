"""firmware/shared/CsiGroup/src/CsiGroupCore.h: 登録の解釈・流し直しの判定・保存の省き方.

基板に頼らない部分だけを PC の C++ コンパイラ（g++）でビルドして確かめる。
g++ が無ければ飛ばす（CI の Linux には入っている）。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HEADER_DIR = ROOT / "firmware" / "shared" / "CsiGroup" / "src"
BUILD_TIMEOUT_SEC = 120
CXX = shutil.which("g++")

pytestmark = pytest.mark.skipif(CXX is None, reason="g++ が無い")

KEY = "00112233445566778899aabbccddeeff"
M1, M2, M3 = "020000000001", "020000000002", "020000000003"
BOOT = 1799980000

PROGRAM = r"""
#include <stdio.h>
#include "CsiGroupCore.h"
using namespace csi_group;

// 使い方: parse <自分の MAC> <引数> | fresh <boot> <ctr> <boot> <ctr>
//         take <自分の MAC> <今の GROUPSET の引数> <届いた ROSTER の引数>
//         step <送る機の数> <上限> | keep <seq> <step> | search <回> <前のチャンネル>
int main(int argc, char **argv) {
  const char *cmd = argv[1];
  if (strcmp(cmd, "parse") == 0) {
    uint8_t mac[MAC_LEN];
    if (!parse_hex(argv[2], mac, MAC_LEN)) return 2;
    Config c;
    uint32_t boot = 0;
    uint8_t key[KEY_LEN] = {};
    const char *reason = parse(argv[3], mac, &c, &boot, key);
    if (reason != nullptr) {
      printf("%s", reason);
      return 0;
    }
    uint8_t other[MAC_LEN] = {2, 0, 0, 0, 0, 0x99};
    printf("ok gid=%04x node=%u roster=%u count=%u boot=%lu mask=%x dummy=%x ", c.gid, c.node,
           c.roster, c.count, (unsigned long)boot, member_mask(c), dummy_mask(c));
    printf("me=%u stranger=%u key0=%02x", node_of(c, mac), node_of(c, other), key[1]);
    return 0;
  }
  if (strcmp(cmd, "take") == 0) {
    uint8_t mac[MAC_LEN];
    if (!parse_hex(argv[2], mac, MAC_LEN)) return 2;
    Config now, want, out;
    uint32_t boot = 0;
    uint8_t key[KEY_LEN] = {};
    if (parse(argv[3], mac, &now, &boot, key) != nullptr) return 2;
    const char *reason = parse_roster(argv[4], &want);
    if (reason != nullptr) {
      printf("%s", reason);
      return 0;
    }
    const char *names[] = {"old", "bad", "update", "leave"};
    const Take take = take_roster(now, want, mac, &out);
    printf("%s", names[static_cast<int>(take)]);
    if (take == Take::UPDATE || take == Take::LEAVE) {
      printf(" gid=%04x node=%u roster=%u count=%u mask=%x changed=%d", out.gid, out.node,
             out.roster, out.count, member_mask(out), roster_digest(out) != roster_digest(now));
    }
    return 0;
  }
  unsigned long v[4] = {};
  for (int i = 2; i < argc && i < 6; i++) v[i - 2] = strtoul(argv[i], nullptr, 10);
  if (strcmp(cmd, "fresh") == 0) {
    Last last;
    last.boot = v[0];
    last.ctr = v[1];
    printf("%d", fresh(last, v[2], v[3]));
  } else if (strcmp(cmd, "step") == 0) {
    printf("%u", auto_step(v[0], 100, v[1]));
  } else if (strcmp(cmd, "search") == 0) {
    printf("%u", search_channel(v[0], 11, v[1], 1, 13));
  } else if (strcmp(cmd, "keep") == 0) {
    printf("%d", keep(v[0], v[1]));
  }
  return 0;
}
"""


@pytest.fixture(scope="module")
def core(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """確かめる用のプログラムをビルドする."""
    work = tmp_path_factory.mktemp("core")
    source = work / "core_test.cpp"
    source.write_text(PROGRAM, encoding="utf-8")
    exe = work / "core_test.exe"
    assert CXX is not None
    subprocess.run([CXX, "-std=c++11", "-Wall", "-Wextra", "-Werror", "-I", str(HEADER_DIR),
                    str(source), "-o", str(exe)], check=True, timeout=BUILD_TIMEOUT_SEC)
    return exe


def run(exe: Path, *args: object) -> str:
    """1 回呼んで出力を返す."""
    return subprocess.run([str(exe), *map(str, args)], check=True, capture_output=True, text=True,
                          encoding="utf-8", timeout=BUILD_TIMEOUT_SEC).stdout


def test_take_roster(core: Path) -> None:
    """新しい版の一覧だけを採り、番号の変更・自分が外れたことを見分ける."""
    from csikit import group

    now = f"41d7 2 3 1={M1},2={M2} {BOOT} {KEY}"
    g = group.Group(gid="41d7", members={1: M1, 2: M2, 3: M3}, key=KEY, roster=4, boot_init=BOOT)
    line = group.roster_command(g)
    assert line.startswith("ROSTER ") and KEY not in line
    assert run(core, "take", M2, now, line.removeprefix("ROSTER ")) == (
        "update gid=41d7 node=2 roster=4 count=3 mask=7 changed=1")
    assert run(core, "take", M2, now, f"4 1={M1},5={M2}") == (
        "update gid=41d7 node=5 roster=4 count=2 mask=11 changed=1")
    assert run(core, "take", M2, now, f"9 1={M1},2={M3}").startswith("leave ")
    assert run(core, "take", M2, now, f"3 1={M1},3={M3}") == "old"
    assert run(core, "take", M2, now, f"2 1={M1},2={M2}") == "old"


@pytest.mark.parametrize(("arg", "reason"), [
    ("4", "bad_args"), (f"0 1={M1},2={M2}", "bad_roster"), (f"65536 1={M1},2={M2}", "bad_roster"),
    (f"4 1={M1}", "bad_members"), (f"4 1={M1},17={M2}", "bad_members"),
    (f"4 1={M1},2={M1}", "duplicate"), (f"4 1={M1},1={M2}", "duplicate"),
    (f"4 1={M1},2={M2} x", "bad_args")])
def test_roster_line_is_checked(core: Path, arg: str, reason: str) -> None:
    """形の違う ROSTER は、理由をつけて断る."""
    assert run(core, "take", M2, f"41d7 2 3 1={M1},2={M2} {BOOT} {KEY}", arg) == reason


def test_dummy_is_known_to_the_firmware(core: Path) -> None:
    """PC が 1 台だけのグループに付ける仮の相手を、ファームも見分ける（本物は数えない）."""
    from csikit import group

    g = group.Group("7f3a", group.assign([M1], {}), KEY, boot_init=BOOT)
    got = run(core, "parse", M1, group.groupset_command(g, 1).removeprefix("GROUPSET "))
    assert "count=2" in got and "mask=3 dummy=2 " in got


def test_parse_accepts_what_the_pc_sends(core: Path) -> None:
    """PC 側（csikit.group）が作る行を、そのまま読める."""
    from csikit import group

    g = group.Group(gid="41d7", members={1: M1, 2: M2, 16: M3}, key=KEY, roster=3, boot_init=BOOT)
    line = group.groupset_command(g, 2)
    assert line.startswith("GROUPSET ")
    assert run(core, "parse", M2, line.removeprefix("GROUPSET ")) == (
        f"ok gid=41d7 node=2 roster=3 count=3 boot={BOOT} mask=8003 dummy=0 "
        "me=2 stranger=0 key0=11")


@pytest.mark.parametrize(("arg", "reason"), [
    (f"41d7 1 1 1={M1},2={M2} {BOOT}", "bad_args"),
    (f"41d7 1 1 1={M1},2={M2} {BOOT} {KEY} x", "bad_args"),
    (f"0000 1 1 1={M1},2={M2} {BOOT} {KEY}", "bad_gid"),
    (f"41d 1 1 1={M1},2={M2} {BOOT} {KEY}", "bad_gid"),
    (f"41d7 0 1 1={M1},2={M2} {BOOT} {KEY}", "bad_node"),
    (f"41d7 17 1 1={M1},2={M2} {BOOT} {KEY}", "bad_node"),
    (f"41d7 1 0 1={M1},2={M2} {BOOT} {KEY}", "bad_roster"),
    (f"41d7 1 1 1={M1} {BOOT} {KEY}", "bad_members"),
    (f"41d7 1 1 1={M1},17={M2} {BOOT} {KEY}", "bad_members"),
    (f"41d7 1 1 1={M1},2 {BOOT} {KEY}", "bad_members"),
    (f"41d7 1 1 1={M1},2=000000000000 {BOOT} {KEY}", "bad_members"),
    (f"41d7 1 1 1={M1},1={M2} {BOOT} {KEY}", "duplicate"),
    (f"41d7 1 1 1={M1},2={M1} {BOOT} {KEY}", "duplicate"),
    (f"41d7 2 1 1={M1},2={M2} {BOOT} {KEY}", "not_me"),
    (f"41d7 1 1 1={M1},2={M2} 5 {KEY}", "bad_boot"),
    (f"41d7 1 1 1={M1},2={M2} 4294967295 {KEY}", "bad_boot"),
    (f"41d7 1 1 1={M1},2={M2} {BOOT} {KEY[:-1]}", "bad_key"),
    (f"41d7 1 1 1={M1},2={M2} {BOOT} {KEY[:-1]}g", "bad_key"),
])
def test_parse_rejects(core: Path, arg: str, reason: str) -> None:
    """形の違う登録は、理由だけを返して断る（鍵は返さない）."""
    assert run(core, "parse", M1, arg) == reason


@pytest.mark.parametrize(("last", "got", "ok"), [
    ((10, 5), (10, 6), 1), ((10, 5), (10, 5), 0), ((10, 5), (10, 4), 0),
    ((10, 5), (11, 1), 1), ((10, 5), (9, 999), 0), ((0, 0), (10, 1), 1),
])
def test_fresh_drops_replays(core: Path, last: tuple[int, int], got: tuple[int, int],
                             ok: int) -> None:
    """同じ・古い番号は捨て、起動回数が進めば通し番号が 1 に戻っても受け付ける."""
    assert run(core, "fresh", *last, *got) == str(ok)


@pytest.mark.parametrize(("nodes", "usb", "sd"), [
    (3, 1, 1), (4, 2, 1), (5, 2, 1), (6, 2, 2), (7, 4, 2), (9, 4, 2), (11, 4, 4), (16, 8, 4)])
def test_auto_step_matches_the_table_in_adr_0010(core: Path, nodes: int, usb: int,
                                                 sd: int) -> None:
    """段の決め方が、ADR 0010 の台数の表（USB 250・SD 400 行/秒）と合う."""
    assert run(core, "step", nodes - 1, 250) == str(usb)
    assert run(core, "step", nodes - 1, 400) == str(sd)


def test_search_visits_home_last_and_every_channel(core: Path) -> None:
    """独りの機は ch11 と前のチャンネルを繰り返し見ながら、1〜13 をすべて回る."""
    seen = [int(run(core, "search", k, 6)) for k in range(39)]
    assert seen[:6] == [11, 1, 6, 11, 2, 6]
    assert set(seen[1::3]) == set(range(1, 14))


def test_keep_leaves_common_rows(core: Path) -> None:
    """段 4 で残る番号は、段 2・1 でも必ず残る."""
    kept = {step: {s for s in range(16) if run(core, "keep", s, step) == "1"}
            for step in (1, 2, 4, 8)}
    assert kept[8] == {0, 8} and kept[4] == {0, 4, 8, 12}
    assert kept[8] < kept[4] < kept[2] < kept[1] == set(range(16))
