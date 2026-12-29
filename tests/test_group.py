"""csikit.group・csikit.mesh: グループへの登録・控え・様子."""

from __future__ import annotations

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
    """外した機の番号は、新しい基板に割り当てる（残った機の番号は変えない）."""
    assert group.assign([M3, M2], {1: M1, 2: M2}) == {1: M3, 2: M2}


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


@pytest.mark.parametrize("case", ["one", "old", "mixed", "lost_copy", "broken_copy"])
def test_plan_refuses(tmp_path: Path, case: str) -> None:
    """登録できない組み合わせは、直し方つきで断る."""
    devices = nodes(M1, M2)
    if case == "one":
        devices.pop("p1")
    elif case == "old":
        devices["p1"] = FakeDevice("rx", M2)
    else:
        g, _ = register(devices, tmp_path)
        if case == "mixed":
            devices["p1"].gid = "ffff"
        elif case == "lost_copy":
            group.store_path(g.gid, tmp_path).unlink()
        else:
            group.store_path(g.gid, tmp_path).write_text('{"schema": 1}', encoding="utf-8")
    words = {"one": "2〜16 台", "old": "csi-node 以外", "mixed": "別々のグループ",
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
