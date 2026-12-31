"""csikit.group・csikit.mesh: グループへの登録・控え・様子."""

from __future__ import annotations

import itertools
import os
import stat
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from csikit import cli, control, doctor, group, mesh, pairing, ports
from tests.fake_boards import FakeClock, FakeDevice, make_opener

M1, M2, M3 = "020000000001", "020000000002", "020000000003"
NOW = 1_800_000_000  # 登録するときの時刻 [UNIX 秒]


def boards_of(devices: dict[str, FakeDevice]) -> list[ports.Board]:
    """偽の基板の WHO を読む."""
    out = [ports.parse_who(d.who(), p, d.baud) for p, d in devices.items()]
    return [b for b in out if b is not None]


def nodes(*macs: str) -> dict[str, FakeDevice]:
    """未登録の csi-node."""
    return {f"p{i}": FakeDevice("node", mac) for i, mac in enumerate(macs)}


def register(devices: dict[str, FakeDevice], base: Path, now: float = NOW, *,
             new_key: bool = False) -> tuple[group.Group, list[ports.Board]]:
    """登録を最後まで通す."""
    clock = FakeClock()
    opener = make_opener(dict(devices))
    boards = boards_of(devices)
    g = group.plan(boards, new_key=new_key, base=base, now=lambda: now)
    done = group.register(boards, g, base, opener, lambda p: ports.identify(
        p, opener=opener, sleep=clock.sleep, clock=clock), clock, clock.sleep)
    return g, done


def test_register_gives_numbers_and_one_key(tmp_path: Path) -> None:
    """全機に同じ番号・鍵を置き、機番号をつないだ順に付け、起動回数が初期値より進む."""
    devices = nodes(M3, M1, M2)
    g, done = register(devices, tmp_path)
    assert [(b.node, b.mac, b.gid, b.nodes) for b in done] == [
        (1, M3, g.gid, 3), (2, M1, g.gid, 3), (3, M2, g.gid, 3)]
    assert {d.key for d in devices.values()} == {g.key}
    assert all(b.boot == NOW + 1 for b in done)


def test_key_is_kept_private(tmp_path: Path) -> None:
    """鍵は repr に出ず、控えは本人だけが読める."""
    g, _ = register(nodes(M1, M2), tmp_path)
    assert g.key not in repr(g)
    path = group.store_path(g.gid, tmp_path)
    assert group.load(g.gid, tmp_path) == g
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_adding_a_board_keeps_numbers_and_key(tmp_path: Path) -> None:
    """1 台足すと、前の機番号・番号・鍵を引き継ぎ、一覧の版が 1 増える."""
    devices = nodes(M1, M2)
    first, _ = register(devices, tmp_path)
    grown = {"new": FakeDevice("node", M3), **devices}
    second, done = register(grown, tmp_path, NOW + 100)
    assert (second.gid, second.key, second.roster) == (first.gid, first.key, 2)
    assert second.members == {1: M1, 2: M2, 3: M3}
    assert all(b.boot > first.boot_init for b in done)


def test_removed_number_is_reused_only_by_a_new_board(tmp_path: Path) -> None:
    """つないでいない機は残し、空いた番号だけを新しい基板に割り当てる."""
    assert group.assign([M3, M2], {1: M1, 2: M2}) == {1: M1, 2: M2, 3: M3}
    assert group.assign([M3], {2: M2, 4: M1}) == {1: M3, 2: M2, 4: M1}


def test_new_key_makes_a_new_group(tmp_path: Path) -> None:
    """--new-key なら、番号も鍵も新しくする（1 台失くしたとき）."""
    devices = nodes(M1, M2)
    first, _ = register(devices, tmp_path)
    second, _ = register(devices, tmp_path, NOW + 100, new_key=True)
    assert second.gid != first.gid and second.key != first.key


def test_clock_going_back_is_refused(tmp_path: Path) -> None:
    """PC の時計が前の起動回数以下なら、基板に何も送らずに止める."""
    devices = nodes(M1, M2)
    register(devices, tmp_path)
    before = [len(d.received) for d in devices.values()]
    with pytest.raises(group.GroupError, match="時計"):
        register(devices, tmp_path, NOW)
    assert [len(d.received) for d in devices.values()] == before


@pytest.mark.parametrize("case", ["old", "mixed", "lost_copy", "broken_copy"])
def test_plan_refuses(tmp_path: Path, case: str) -> None:
    """登録できない組み合わせは、直し方つきで断る."""
    devices = nodes(M1, M2)
    if case == "old":
        devices["p1"] = FakeDevice("rx", M2)
    else:
        g, _ = register(devices, tmp_path)
        if case == "mixed":
            devices["p1"].gid = "ffff"
        elif case == "lost_copy":
            group.store_path(g.gid, tmp_path).unlink()
        else:
            group.store_path(g.gid, tmp_path).write_text('{"schema": 1}', encoding="utf-8")
    words = {"old": "csi-node 以外", "mixed": "別々のグループ",
             "lost_copy": "--new-key", "broken_copy": "壊れて"}
    with pytest.raises(group.GroupError, match=words[case]):
        group.plan(boards_of(devices), base=tmp_path, now=lambda: NOW + 100)


def test_refused_registration_does_not_show_the_key(tmp_path: Path) -> None:
    """基板が断ったら、理由だけを出す（鍵・送った行は出さない）."""
    devices = nodes(M1, M2)
    devices["p1"].refuse_pairset = "nvs_write"
    with pytest.raises(pairing.PairError, match="reason=nvs_write") as e:
        register(devices, tmp_path)
    key = devices["p0"].key
    assert key is not None and key not in str(e.value)


def talk(devices: dict[str, FakeDevice]) -> tuple[ports.Opener, FakeClock]:
    """偽の基板と話す道具."""
    return make_opener(dict(devices)), FakeClock()


def test_mesh_status_and_duty(tmp_path: Path) -> None:
    """1 台から見た他の機を読む。役割を変えると WHO に出る."""
    devices = nodes(M1, M2, M3)
    _, done = register(devices, tmp_path)
    opener, clock = talk(devices)
    st = mesh.status(done[0], opener, clock, clock.sleep)
    assert st.complete and [p.node for p in st.peers] == [2, 3]
    assert st.peers[0].loss_ratio == pytest.approx(0.01)
    assert (st.tx_power_dbm, st.peers[0].tx_power_dbm) == (17.75, 19.5)
    devices["p0"].missing_nodes = "3"
    st = mesh.status(done[0], opener, clock, clock.sleep)
    assert not st.complete and st.peers[1].state == "never"
    assert st.peers[1].tx_power_dbm is None
    assert mesh.set_duty(done[1], "tx", opener, clock, clock.sleep).ok
    assert not boards_of(devices)[1].receives and boards_of(devices)[0].receives


def test_mesh_needs_a_registered_node() -> None:
    """受信機や未登録の基板には、理由をつけて断る."""
    devices = {"p0": FakeDevice("rx", M1), "p1": FakeDevice("node", M2)}
    opener, clock = talk(devices)
    rx, fresh = boards_of(devices)
    with pytest.raises(control.ControlError, match="csi-node"):
        mesh.status(rx, opener, clock, clock.sleep)
    with pytest.raises(control.ControlError, match="no_key"):
        mesh.status(fresh, opener, clock, clock.sleep)


def test_groupset_cannot_go_through_control() -> None:
    """鍵を含む命令は control から送らない."""
    board = boards_of(nodes(M1))[0]
    with pytest.raises(control.ControlError):
        control.send(board, "GROUPSET x")


def level_of(checks: list[doctor.Check]) -> dict[str, doctor.Level]:
    """項目の名前 → 結果（後のものが勝つ）."""
    return {c.name: c.level for c in checks}


def test_doctor_checks_the_group(tmp_path: Path) -> None:
    """登録済みなら OK。未登録・混在・番号違い・重なりは NG、版の違いは情報."""
    devices = nodes(M1, M2)
    assert level_of(doctor.check_group(boards_of(devices)))["グループ"] is doctor.Level.NG
    register(devices, tmp_path)
    good = boards_of(devices)
    assert [c.level for c in doctor.check_group(good)] == [doctor.Level.OK]
    for bad in (replace(good[1], gid="ffff"), replace(good[1], node=good[0].node),
                boards_of({"p9": FakeDevice("tx", M3)})[0]):
        checks = doctor.check_group([good[0], bad])
        assert [c.level for c in checks] == [doctor.Level.NG]
    checks = doctor.check_group([good[0], replace(good[1], fw="1001-0000000")])
    assert level_of(checks)["版"] is doctor.Level.INFO
    assert doctor.check_group(boards_of({"p9": FakeDevice("tx", M3)})) == []


def wipe(d: FakeDevice) -> None:
    """書き込み直したのと同じに、登録を消す."""
    d.gid, d.node, d.members, d.key, d.boot, d.roster = "0000", 0, {}, None, 0, 0


def test_plan_finds_the_old_group_after_a_wipe(tmp_path: Path) -> None:
    """登録が消えた基板は、控えの MAC から元のグループに戻る。候補が 2 つなら選んでもらう."""
    devices = nodes(M1, M2, M3)
    first, _ = register(devices, tmp_path)
    for d in devices.values():
        wipe(d)
    second = group.plan(boards_of(devices)[:2], base=tmp_path, now=lambda: NOW + 100)
    assert (second.gid, second.key, second.members) == (first.gid, first.key, first.members)
    other = group.plan(boards_of(devices), new_key=True, base=tmp_path, now=lambda: NOW + 200)
    group.save(other, tmp_path)
    with pytest.raises(group.GroupError, match="--gid") as e:
        group.plan(boards_of(devices), base=tmp_path, now=lambda: NOW + 300)
    assert first.key not in str(e.value) and M1 not in str(e.value)
    chosen = group.plan(boards_of(devices), base=tmp_path, now=lambda: NOW + 300, gid=first.gid)
    assert chosen.gid == first.gid


def test_changing_members(tmp_path: Path) -> None:
    """足す・交換・外すで、版が 1 つ上がり、ほかの機番号は変わらない。無理な変更は断る."""
    first, done = register(nodes(M1, M2, M3), tmp_path)
    fresh = boards_of({"p": FakeDevice("node", "020000000004")})[0]
    added = group.with_member(first, fresh, now=lambda: NOW + 9)
    assert added.members == {**first.members, 4: fresh.mac} and added.roster == first.roster + 1
    swapped = group.with_member(first, fresh, 2, now=lambda: NOW + 9)
    assert swapped.members == {1: M1, 2: fresh.mac, 3: M3}
    assert group.without(first, 3).members == {1: M1, 2: M2}
    assert group.roster_command(added).startswith("ROSTER 2 1=") and first.key not in (
        group.roster_command(added))
    with pytest.raises(group.GroupError, match="もう N3"):
        group.with_member(first, done[2], 2, now=lambda: NOW + 9)
    with pytest.raises(group.GroupError, match="いません"):
        group.without(first, 9)
    alone = group.without(group.without(first, 3), 1)
    assert alone.real == {2: M2} and alone.dummies == {1}
    with pytest.raises(group.GroupError, match="最後の 1 台"):
        group.without(alone, 2)
    with pytest.raises(group.GroupError, match="いません"):
        group.without(alone, 1)
    with pytest.raises(group.GroupError, match="古い"):
        group.without(first, 3, seen=first.roster + 1)


def test_one_board_gets_a_dummy(tmp_path: Path) -> None:
    """1 台だけなら仮の相手が付き、本物を足すとその番号に入れ替わる。書き直しても増えない."""
    devices = nodes(M1)
    first, done = register(devices, tmp_path)
    assert first.members == {1: M1, 2: group.dummy_mac(2)} and done[0].nodes == 2
    again, _ = register(devices, tmp_path, NOW + 100)
    assert (again.gid, again.members) == (first.gid, first.members)
    fresh = boards_of({"p": FakeDevice("node", M2)})[0]
    pair = group.with_member(again, fresh, now=lambda: NOW + 200)
    assert pair.members == {1: M1, 2: M2} and not pair.dummies
    assert group.with_member(again, fresh, 2, now=lambda: NOW + 200).members == pair.members


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, FakeDevice]:
    """登録済みの 3 台（p0〜p2）。電波は互いに届く。辞書から外すと USB から抜ける."""
    devices = nodes(M1, M2, M3)
    monkeypatch.setenv(group.CONFIG_ENV, str(tmp_path))
    register(devices, tmp_path)
    air = list(devices.values())
    for d in air:
        d.air = air
    clock = FakeClock()

    def opener(port: str, baud: int) -> ports.SerialPort:
        return make_opener(dict(devices))(port, baud)

    def identify(port: str) -> ports.Board | None:
        return ports_identify(port, opener=opener, sleep=clock.sleep, clock=clock)

    def flash_node(port: str, image: Path, esptool: str) -> None:
        wipe(devices[port])
        devices[port].role = "node"

    ports_identify, real_send, real_register = ports.identify, control.send, group.register
    monkeypatch.setattr(ports, "list_ports", lambda: [
        ports.PortInfo(p, "", 0x1A86, 0x55D4) for p in devices])
    monkeypatch.setattr(ports, "find_boards", lambda infos: (
        boards_of({p: d for p, d in devices.items() if d.answers_who}),
        {p: "" for p, d in devices.items() if not d.answers_who}))
    monkeypatch.setattr(ports, "identify", identify)
    monkeypatch.setattr(control, "send", lambda board, command, *a, **k: real_send(
        board, command, opener, clock, clock.sleep, on_line=k.get("on_line")))
    ticks = itertools.count(NOW + 100, 100)  # 登録のたびに進む UNIX 秒
    real_plan, real_with = group.plan, group.with_member
    monkeypatch.setattr(group, "plan", lambda boards, **k: real_plan(
        boards, now=lambda: next(ticks), **k))
    monkeypatch.setattr(group, "with_member", lambda *a: real_with(*a, now=lambda: next(ticks)))
    real_swapped = group.swapped
    monkeypatch.setattr(group, "swapped", lambda *a: real_swapped(*a, now=lambda: next(ticks)))
    monkeypatch.setattr(group, "register", lambda boards, g: real_register(
        boards, g, None, opener, identify, clock, clock.sleep))
    real_wait, real_role, real_clear = mesh.wait_roster, pairing.wait_role, pairing.wait_cleared
    monkeypatch.setattr(mesh, "wait_roster", lambda b, r, skip=(): real_wait(
        b, r, skip, clock=clock, sleep=clock.sleep))
    monkeypatch.setattr(pairing, "wait_role", lambda p, r: real_role(
        p, r, identify, clock, clock.sleep))
    monkeypatch.setattr(pairing, "wait_cleared", lambda b: real_clear(
        b, identify, clock, clock.sleep))
    monkeypatch.setattr(cli.flash, "find_esptool", lambda: "esptool")
    monkeypatch.setattr(cli.flash, "check_image", lambda path: path)
    monkeypatch.setattr(cli.flash, "write_image", flash_node)
    return devices


def test_cli_reflash_keeps_the_group(lab: dict[str, FakeDevice],
                                     capsys: pytest.CaptureFixture[str]) -> None:
    """全機でも一部でも、書き込み直すと元の番号・鍵・機番号に戻る。--new-key なら新しくなる."""
    gid, key = lab["p0"].gid, lab["p0"].key
    assert cli.main(["flash", "--group", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "引き継ぎます" in out and "PC の日時を教えました" in out and "wifi --ssid" in out
    assert any(c.startswith("TIME ") for c in lab["p0"].received)
    assert [(d.gid, d.key, d.node) for d in lab.values()] == [
        (gid, key, 1), (gid, key, 2), (gid, key, 3)]
    n3 = lab.pop("p2")
    assert cli.main(["flash", "--group", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "N3 は、一覧に残します" in out and "全 3 台が新しい一覧" in out
    assert (n3.gid, n3.node, n3.roster) == (gid, 3, lab["p0"].roster)
    assert cli.main(["flash", "--group", "--yes", "--ports", "p1"]) == 0
    assert lab["p1"].node == 2
    assert cli.main(["flash", "--group", "--yes", "--new-key"]) == 0
    assert lab["p0"].gid != gid and n3.gid == gid


def test_cli_reflash_stops_before_writing(lab: dict[str, FakeDevice],
                                          capsys: pytest.CaptureFixture[str]) -> None:
    """控えが無い・決められないときは、書き込む前に止める（登録が消えない）."""
    gid = lab["p0"].gid
    group.store_path(gid).unlink()
    assert cli.main(["flash", "--group", "--yes"]) == 1
    assert "控えがこの PC にありません" in capsys.readouterr().err
    assert all(d.gid == gid for d in lab.values())


def test_cli_remove_and_add(lab: dict[str, FakeDevice],
                            capsys: pytest.CaptureFixture[str]) -> None:
    """外す機だけをつないで外し、同じ機だけをつないで足す。ほかの機には電波で伝わる."""
    n1, n2 = lab.pop("p0"), lab.pop("p1")
    n3 = lab["p2"]
    gid, key = n3.gid, n3.key
    assert cli.main(["mesh", "remove", "N3", "--yes"]) == 0
    assert not n3.paired and n3.key is None
    assert n1.members == n2.members == {1: M1, 2: M2}
    capsys.readouterr()
    assert cli.main(["mesh", "add"]) == 0
    assert "N3（p2）を登録しました（全 3 台）" in capsys.readouterr().out
    assert (n3.gid, n3.key, n3.node) == (gid, key, 3)
    assert n1.members == n3.members and n1.roster == n3.roster
    assert cli.main(["mesh", "add", "--port", "p2"]) == 1
    assert "もうグループ" in capsys.readouterr().err


def test_cli_add_needs_to_know_the_group(lab: dict[str, FakeDevice],
                                         capsys: pytest.CaptureFixture[str]) -> None:
    """新しい機だけをつなぎ、控えが 2 つあれば --gid を求める。まっさらな基板には書き込む."""
    joined = [lab.pop(p) for p in ("p0", "p1", "p2")]
    group.save(replace(group.need(joined[0].gid), gid="beef"))
    lab["new"] = FakeDevice("node", "020000000004", answers_who=False, air=joined)
    new = lab["new"]
    assert cli.main(["mesh", "add"]) == 1
    assert "--gid" in capsys.readouterr().err
    new.role, new.answers_who = "rx", True
    assert cli.main(["mesh", "add", "--gid", joined[0].gid, "--yes"]) == 0
    assert new.role == "node" and new.node == 4
    assert all(d.members == new.members for d in joined)


def test_cli_replace(lab: dict[str, FakeDevice], capsys: pytest.CaptureFixture[str]) -> None:
    """交換すると同じ番号を引き継ぎ、前の機は登録と鍵を失う."""
    old = lab.pop("p1")
    lab["new"] = FakeDevice("node", "020000000004", air=old.air)
    assert cli.main(["mesh", "replace", "N2"]) == 0
    assert "前の N2" in capsys.readouterr().out
    assert lab["new"].node == 2 and not old.paired
    assert lab["p0"].members == {1: M1, 2: "020000000004", 3: M3}
    assert cli.main(["mesh", "replace", "N9", "--port", "new"]) == 1


def test_cli_remove_when_away(lab: dict[str, FakeDevice],
                              capsys: pytest.CaptureFixture[str]) -> None:
    """電波の届かない機を外すと、鍵が残っていることを知らせる。伝わっていない機も示す."""
    n2, n3 = lab.pop("p1"), lab.pop("p2")
    n2.off = n3.off = True
    lab["p0"].missing_nodes = "2,3"
    assert cli.main(["mesh", "remove", "3", "--yes"]) == 0
    err = capsys.readouterr().err
    assert "鍵が残っています" in err and "N2 にはまだ伝わっていません" in err
    assert n3.paired and lab["p0"].members == {1: M1, 2: M2}


def test_cli_remove_can_be_repeated(lab: dict[str, FakeDevice]) -> None:
    """控えだけ進んで止まっても、もう一度実行すれば配り直す."""
    group.save(group.without(group.need(lab["p0"].gid), 3))
    assert cli.main(["mesh", "remove", "N3", "--yes"]) == 0
    assert lab["p0"].members == lab["p1"].members == {1: M1, 2: M2}
    assert not lab["p2"].paired
    assert cli.main(["mesh", "remove", "N3", "--yes"]) == 1


def test_cli_one_board_group(lab: dict[str, FakeDevice],
                             capsys: pytest.CaptureFixture[str]) -> None:
    """1 台だけのグループを作り、状態・記録・チャンネルを見て、機を足すと仮の相手が消える."""
    n1, n2 = lab.pop("p0"), lab.pop("p1")
    n3 = lab["p2"]
    assert cli.main(["flash", "--group", "--yes", "--new-key"]) == 0
    out = capsys.readouterr().out
    assert "1 台だけの新しいグループ" in out and "仮の相手 N2" in out
    assert n3.members == {1: M3, 2: group.dummy_mac(2)}
    n3.missing_nodes = "2"
    assert cli.main(["mesh", "status"]) == 0
    out = capsys.readouterr().out
    assert "1/1 台" in out and "N2: 仮の相手" in out
    assert cli.main(["mesh", "start"]) == 0 and cli.main(["mesh", "stop"]) == 0
    assert capsys.readouterr().err == ""
    assert cli.main(["channel", "6"]) == 1
    assert "1 台だけのグループ" in capsys.readouterr().err
    n3.missing_nodes = "-"
    wipe(n2)
    lab["p1"] = n2
    assert cli.main(["mesh", "add"]) == 0
    assert "N2（p1）を登録しました（全 2 台）" in capsys.readouterr().out
    assert n3.members == n2.members == {1: M3, 2: M2} and n1.gid != n2.gid


def test_cli_remove_down_to_one(lab: dict[str, FakeDevice],
                                capsys: pytest.CaptureFixture[str]) -> None:
    """2 台から 1 台を外すと、残りに仮の相手が付き、外した機は登録を失う。最後の 1 台は外せない."""
    assert cli.main(["mesh", "remove", "N3", "--yes"]) == 0
    assert cli.main(["mesh", "remove", "N2", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "仮の相手 N2" in out and "全 1 台が新しい一覧" in out
    assert lab["p0"].members == {1: M1, 2: group.dummy_mac(2)} and not lab["p1"].paired
    assert cli.main(["mesh", "remove", "N1", "--yes"]) == 1
    assert "最後の 1 台" in capsys.readouterr().err


def test_cli_swap(lab: dict[str, FakeDevice], capsys: pytest.CaptureFixture[str]) -> None:
    """2 台の番号だけが入れ替わり、鍵・グループの番号・ほかの機はそのまま。控えも変わる."""
    gid, key = lab["p0"].gid, lab["p0"].key
    assert cli.main(["mesh", "swap", "N1", "N3", "--yes"]) == 0
    assert "place new" in capsys.readouterr().out
    assert [(d.gid, d.key, d.node) for d in lab.values()] == [
        (gid, key, 3), (gid, key, 2), (gid, key, 1)]
    assert group.need(gid).members == {1: M3, 2: M2, 3: M1} == lab["p1"].members


def test_cli_swap_refuses(lab: dict[str, FakeDevice], monkeypatch: pytest.MonkeyPatch,
                          capsys: pytest.CaptureFixture[str]) -> None:
    """同じ番号・いない番号・記録中・確認で n・全機がつながっていないときは、何も変えない."""
    before = group.need(lab["p0"].gid)
    assert cli.main(["mesh", "swap", "N1", "N1", "--yes"]) == 1
    assert cli.main(["mesh", "swap", "N1", "N9", "--yes"]) == 1
    lab["p1"].recording = True
    assert cli.main(["mesh", "swap", "N1", "N3", "--yes"]) == 1
    assert "記録中" in capsys.readouterr().err
    lab["p1"].recording = False
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert cli.main(["mesh", "swap", "N1", "N3"]) == 1
    del lab["p1"]
    assert cli.main(["mesh", "swap", "N1", "N3", "--yes"]) == 1
    assert "つないでいない機: N2" in capsys.readouterr().err
    assert group.need(before.gid) == before and lab["p0"].node == 1


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, FakeDevice]:
    """登録済みの 3 台を cli につなぐ."""
    devices = nodes(M1, M2, M3)
    register(devices, tmp_path)
    clock = FakeClock()
    opener = make_opener(dict(devices))
    real_send = control.send
    monkeypatch.setattr(cli.ports, "list_ports", lambda: [])
    monkeypatch.setattr(cli.ports, "find_boards", lambda infos: (boards_of(devices), {}))
    monkeypatch.setattr(cli.ports, "identify", lambda port: next(
        (b for b in boards_of(devices) if b.port == port), None))
    monkeypatch.setattr(control, "send", lambda board, command, *a, **k: real_send(
        board, command, opener, clock, clock.sleep, on_line=k.get("on_line")))
    return devices


def test_cli_mesh_and_channel(wired: dict[str, FakeDevice],
                              capsys: pytest.CaptureFixture[str]) -> None:
    """Mesh status・mesh role・channel が、つないだ 1 台を通して効く."""
    assert cli.main(["mesh", "status"]) == 0
    out = capsys.readouterr().out
    assert "3/3 台" in out and "出力 19.5 dBm" in out
    assert cli.main(["channel", "6"]) == 0
    assert "全 3 台が了解" in capsys.readouterr().out
    wired["p0"].missing_nodes = "2"
    assert cli.main(["channel", "1"]) == 1
    err = capsys.readouterr().err
    assert "足りない機番号 2" in err and "元のチャンネルのまま" in err
    assert cli.main(["mesh", "status"]) == 1
    assert "N2: まだ見えない" in capsys.readouterr().out
    assert cli.main(["mesh", "role", "rx", "--port", "p2"]) == 0
    assert wired["p2"].duty == "rx"


def test_cli_asks_for_a_port_when_many_nodes_receive(wired: dict[str, FakeDevice],
                                                     capsys: pytest.CaptureFixture[str]) -> None:
    """CSI を出す機が 2 台以上なら --port を求め、1 台だけならそれを使う."""
    assert cli.main(["record", "--duration", "1", "--label", "x"]) == 1
    assert "--port" in capsys.readouterr().err
    wired["p0"].duty = wired["p1"].duty = "tx"
    assert cli.find_role("rx").port == "p2"


def test_cli_unpair_clears_the_group(wired: dict[str, FakeDevice]) -> None:
    """Csikit unpair は、csi-node ではグループの登録を消す."""
    assert cli.main(["unpair", "--yes"]) == 0
    assert not any(d.paired for d in wired.values())


def test_cli_unpair_one_board(wired: dict[str, FakeDevice],
                              capsys: pytest.CaptureFixture[str]) -> None:
    """--port なら、その 1 台の登録だけを消し、グループへの戻し方を出す."""
    wired["p0"].wifi = wired["p1"].wifi = True
    assert cli.main(["unpair", "--port", "p1", "--yes"]) == 0
    assert not wired["p1"].wifi and wired["p0"].wifi
    assert [d.paired for d in wired.values()] == [True, False, True]
    assert "mesh add" in capsys.readouterr().out
    assert cli.main(["unpair", "--port", "none", "--yes"]) == 1


def test_cli_set_one_or_all(wired: dict[str, FakeDevice],
                            capsys: pytest.CaptureFixture[str]) -> None:
    """--node・--port は 1 台だけ、--all はつないだ全機。再起動で残るかも伝える."""
    assert cli.main(["mesh", "set", "txpower", "8", "--node", "N2"]) == 0
    out = capsys.readouterr().out
    assert "機 N2（p1）: txpower を 8.00 dBm にしました" in out and "既定に戻ります" in out
    assert [d.tx_power_dbm for d in wired.values()] == [19.5, 8, 19.5]
    assert cli.main(["mesh", "set", "sdformat", "CSV", "--port", "p2"]) == 0
    assert "csv にしました\n再起動しても残ります" in capsys.readouterr().out
    assert cli.main(["mesh", "set", "role", "rx", "--node", "3"]) == 0
    assert wired["p2"].duty == "rx" and wired["p0"].duty == "both"
    assert cli.main(["mesh", "set", "step", "auto", "--all"]) == 0
    assert "（自動）" in capsys.readouterr().out
    assert cli.main(["mesh", "set", "rotate", "600", "--all"]) == 0
    assert [d.settings["SDROTATE"] for d in wired.values()] == ["600"] * 3


def test_cli_set_goes_on_after_a_refusal(wired: dict[str, FakeDevice],
                                         capsys: pytest.CaptureFixture[str]) -> None:
    """1 台が断っても残りに続け、終了コード 1。つないでいない機があれば知らせる."""
    wired["p0"].recording = True
    del wired["p2"]
    assert cli.main(["mesh", "set", "txpower", "2", "--all"]) == 1
    got = capsys.readouterr()
    assert "機 N1（p0）: 断られました" in got.err and "機 N2（p1）" in got.out
    assert "3 台のうち、つないだ 2 台" in got.err
    assert wired["p1"].tx_power_dbm == 2


@pytest.mark.parametrize(("item", "value"), [
    ("txpower", "21"), ("txpower", "nan"), ("txpower", "x"), ("role", "no"), ("step", "3"),
    ("sdformat", "zip"), ("rotate", "5"), ("rotate", "1.5")])
def test_cli_set_checks_the_value_first(wired: dict[str, FakeDevice], item: str, value: str,
                                        capsys: pytest.CaptureFixture[str]) -> None:
    """受け付けない値は、1 台にも送らずに断る."""
    before = [list(d.received) for d in wired.values()]
    assert cli.main(["mesh", "set", item, value, "--all"]) == 1
    assert f"{item} の値は" in capsys.readouterr().err
    assert [list(d.received) for d in wired.values()] == before


def test_cli_set_needs_to_know_the_board(wired: dict[str, FakeDevice],
                                         capsys: pytest.CaptureFixture[str]) -> None:
    """いない番号・別々のグループは断る。--gid で決められる。対象の指定は必須."""
    assert cli.main(["mesh", "set", "txpower", "8", "--node", "N9"]) == 1
    assert "N9が USB でつながっていません" in capsys.readouterr().err
    assert cli.main(["mesh", "set", "txpower", "8", "--port", "none"]) == 1
    wired["p2"].gid = "beef"
    assert cli.main(["mesh", "set", "txpower", "8", "--all"]) == 1
    assert "--gid" in capsys.readouterr().err
    assert cli.main(["mesh", "set", "txpower", "8", "--all", "--gid", "beef"]) == 0
    assert [d.tx_power_dbm for d in wired.values()] == [19.5, 19.5, 8]
    with pytest.raises(SystemExit):
        cli.main(["mesh", "set", "txpower", "8"])


def test_cli_txpower_points_to_mesh_set(wired: dict[str, FakeDevice],
                                        capsys: pytest.CaptureFixture[str]) -> None:
    """2 台用の txpower をグループの機に使うと、mesh set を案内する."""
    assert cli.main(["txpower", "8"]) == 1
    assert "mesh set txpower" in capsys.readouterr().err


def test_cli_group_options_need_group(capsys: pytest.CaptureFixture[str]) -> None:
    """--ports などは --group なしでは断る。1 台・重なりも断る."""
    assert cli.main(["flash", "--ports", "p0", "p1"]) == 1
    assert "--group" in capsys.readouterr().err
    assert cli.main(["flash", "--group", "--ports", "p0"]) == 1
    assert cli.main(["flash", "--group", "--ports", "p0", "p0"]) == 1
    assert "2 回" in capsys.readouterr().err


def test_cli_start_mark_stop(wired: dict[str, FakeDevice],
                             capsys: pytest.CaptureFixture[str]) -> None:
    """Mesh start は日時を教えてから始め、カードの無い機を知らせる。二重の開始・停止は断る."""
    wired["p0"].no_card = "2"
    assert cli.main(["mesh", "start"]) == 0
    out = capsys.readouterr()
    assert "SD に記録中の機番号: 1,3" in out.out and "記録しない機番号: 2" in out.err
    assert [c.split()[0] for c in wired["p0"].received if c][-2:] == ["TIME", "MSTART"]
    assert cli.main(["mesh", "status"]) == 0
    assert "記録中（sid 7f3a91c2）" in capsys.readouterr().out
    assert cli.main(["mesh", "start"]) == 1
    assert "もう記録中" in capsys.readouterr().err
    wired["p0"].missing_nodes = "3"
    assert cli.main(["mesh", "mark", "door"]) == 0
    assert "印が届かなかった機番号: 3" in capsys.readouterr().err
    assert cli.main(["mesh", "mark", "ドア"]) == 1
    assert cli.main(["mesh", "stop"]) == 0
    assert "返事が無い機番号: 3" in capsys.readouterr().err
    assert cli.main(["mesh", "mark"]) == 1


def test_teach_time_uses_seconds_for_the_receiver() -> None:
    """2 台用の受信機には秒、csi-node にはミリ秒で教える."""
    for role, digits in (("rx", 10), ("node", 13)):
        d = FakeDevice(role, M1, key="0" * 32, node=1, members={1: M1})
        devices = {"p0": d}
        opener, clock = talk(devices)
        assert mesh.teach_time(boards_of(devices)[0], opener, clock, clock.sleep).ok
        assert len(d.received[-1].split()[1]) == digits


def test_time_command_has_ms_and_offset() -> None:
    """日時は [ms]、UTC からの差は [sec]."""
    t = datetime(2027, 1, 15, 14, 0, 0, 250000, tzinfo=timezone(timedelta(hours=9)))
    ms, tz = mesh.time_command(t).split()[1:]
    local = t.astimezone().utcoffset()
    assert int(ms) == round(t.timestamp() * 1000) and local is not None
    assert int(tz) == local.total_seconds()


def test_mesh_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Mesh check は、説明のつかない差があれば終了コード 1."""
    good = tmp_path / "a.csv"
    lines = [f"# tx id=2 mac={M2} name=N2", "# mesh session sid=1 usb_step=1 sd_step=1",
             *(f"CSI,0,{M2},{s},-40" for s in range(8)),
             f"# rxlist node=2 boot=9 base=0 bits=ff{'0' * 30}"]
    good.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert cli.main(["mesh", "check", str(good)]) == 0
    assert "N2 から: 行 8/8" in capsys.readouterr().out
    good.write_text("\n".join(x for x in lines if ",5,-40" not in x) + "\n", encoding="utf-8")
    assert cli.main(["mesh", "check", str(good)]) == 1
    good.write_text("CSI,1\n", encoding="utf-8")
    assert cli.main(["mesh", "check", str(good)]) == 1
