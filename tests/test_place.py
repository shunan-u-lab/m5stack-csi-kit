"""配置（csikit.layout・place）と、記録ごとに 1 つのメタデータ（csikit.sessions）."""

from __future__ import annotations

import hashlib
import itertools
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from csikit import cli, io, layout, merge, meta, place, rawzst, sessions
from tests.test_merge import SID, make

START = "2027-01-15T14:00:00.000+09:00"
GID = "41d7"  # tests/test_merge.py の模擬の記録のグループ


def record(folder: Path, sid: str = SID, start: str | None = START, level: int = -40,
           power: float = 19.5) -> list[Path]:
    """3 台分の模擬の記録を置く（level は N2 → N1 の RSSI [dBm]）."""
    import zlib

    work = folder.parent / "work"  # 同じ名前の、前の記録を上書きしない
    work.mkdir(parents=True, exist_ok=True)
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for sim in make().values():
        path = sim.save(work)
        head = ([f"# capture start={start}"] if start else []) + [
            f"# mac=0200000000{sim.node:02x} channel=11 tx_power_dbm={power:.2f} fw=1230-abcdef0"]
        lines = []
        for line in path.read_text("ascii").replace(SID, sid).splitlines():
            if sim.node == 1 and line.startswith("CSI,") and ",020000000002," in line:
                body = line.rpartition("*")[0].replace(",-40,", f",{level},")
                line = f"{body}*{zlib.crc32(body.encode()):08x}"
            if line.startswith("# clock "):  # 模擬の日時を start に合わせる
                at = int(line.split("unix_ms=")[1].split()[0]) - 1_800_000_000_000 - 5000
                base = datetime.fromisoformat(start or START).timestamp() * 1000
                line = re.sub(r"unix_ms=\d+", f"unix_ms={int(base + at)}", line)
                if start is None:
                    continue
            lines.append(line)
        path.unlink()
        path = folder / path.name.replace(SID, sid)
        path.write_text("\n".join([*head, *lines]) + "\n", encoding="ascii")
        out.append(path)
    return out


def at(text: str) -> datetime:
    """日時を読む."""
    return datetime.fromisoformat(text)


def some_layout(name: str = "L01", since: str = "2027-01-15T13:00:00+09:00",
                **kw: object) -> layout.Layout:
    """3-4-5 の三角形に置いた配置."""
    nodes = {1: layout.Place(1, 0.0, 0.0, 1.0), 2: layout.Place(2, 3.0, 0.0, 1.0),
             3: layout.Place(3, 3.0, 4.0, 1.0)}
    return layout.Layout(name, GID, at(since), nodes, **{"room": "room-A", **kw})  # type: ignore[arg-type]


class Lab:
    """data/ の代わりのフォルダと、命令の呼び出し."""

    def __init__(self, base: Path) -> None:
        """置き場を決める."""
        self.raw, self.meta = base / "raw", base / "meta"
        self.layouts, self.out = base / "layouts", base / "out"
        self.meta.mkdir()

    def run(self, *args: str) -> int:
        """命令を実行する."""
        where = ["--dir", str(self.raw), "--layouts", str(self.layouts), "--meta-dir",
                 str(self.meta)]
        return cli.main([*args, *where, *(["--out", str(self.out)] if args[0] == "merge" else [])])


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    """空の置き場."""
    return Lab(tmp_path)


def test_layout_roundtrip_and_distances(tmp_path: Path) -> None:
    """書いて読むと同じ。距離は座標から計算し、分からなければ None。上書きしない."""
    one = some_layout()
    path = layout.save(one, tmp_path)
    assert layout.load(path) == one and layout.next_name([one]) == "L02"
    assert layout.distances(one) == [(1, 2, 3.0), (1, 3, 5.0), (2, 3, 4.0)]
    with pytest.raises(layout.LayoutError, match="上書きしません"):
        layout.save(one, tmp_path)
    part = layout.Layout("L02", GID, one.valid_from, {1: one.nodes[1], 2: layout.Place(2)})
    assert layout.load(layout.save(part, tmp_path)).distance_m(1, 2) is None
    assert "不明" in "\n".join(layout.describe(part))


def test_example_layout_is_valid() -> None:
    """記入例を読める."""
    example = Path(__file__).resolve().parent.parent / "examples" / "layouts" / "L01.toml"
    assert set(layout.load(example).nodes) == {1, 2}


@pytest.mark.parametrize(("change", "word"), [
    (("schema = 1", "schema = 9"), "schema"), (('gid = "41d7"', 'gid = "x"'), "gid"),
    (('layout = "L01"', 'layout = "L09"'), "一致しません"), (("+09:00", ""), "タイムゾーン"),
    (("x_m = 0.0", "x_m = 340000"), "大きすぎます"), (("x_m = 0.0", 'x_m = "a"'), "x_m"),
    (("node = 2", "node = 1"), "重なっています"), (("room =", "room"), "読めません")])
def test_broken_layout_is_refused(tmp_path: Path, change: tuple[str, str], word: str) -> None:
    """形の違う配置は、理由を出して止める（黙って飛ばさない）."""
    path = layout.save(some_layout(), tmp_path)
    path.write_text(path.read_text("utf-8").replace(*change), encoding="utf-8")
    with pytest.raises(layout.LayoutError, match=word):
        layout.load_all(tmp_path)


def test_resolve_never_guesses() -> None:
    """始まりの時刻に有効なものを当てる。決められなければ理由を返す."""
    l1, l2 = some_layout(), some_layout("L02", "2027-01-15T15:00:00+09:00")
    both = [l1, l2]
    assert layout.resolve(both, GID, at("2027-01-15T14:00:00+09:00"))[0] == l1
    assert layout.resolve(both, GID, at("2027-01-15T15:00:00+09:00"))[0] == l2
    assert layout.resolve(both, GID, at("2027-01-15T14:00:00+09:00"), "L02")[0] == l2
    for args, why in [((both, GID, at("2027-01-15T12:00:00+09:00")), "配置が無い"),
                      ((both, "ffff", at("2027-01-15T16:00:00+09:00")), "配置が無い"),
                      ((both, GID, None), "日時が分からない"),
                      ((both, GID, None, "L09"), "L09"),
                      ((both, "ffff", None, "L01"), "別のグループ"),
                      (([l1, some_layout("L03")], GID, at(START)), "2 つ以上")]:
        found, reason = layout.resolve(*args)
        assert found is None and why in reason


def test_one_meta_for_all_files_in_any_order(tmp_path: Path) -> None:
    """どの順で取り込んでも 1 つにまとまり、人が書いた欄とコメントが残る."""
    paths = record(tmp_path / "raw")
    for k, order in enumerate(itertools.permutations(paths)):
        folder = tmp_path / f"meta{k}"
        out = meta.write_draft(order[0], folder, "exp01")
        text = out.read_text("utf-8").replace('purpose = "TODO"', 'purpose = "通り道"  # 控え')
        out.write_text(text, encoding="utf-8")
        for p in order[1:]:
            assert meta.write_draft(p, folder) == out
        with pytest.raises(FileExistsError):
            meta.write_draft(order[1], folder)
        assert [p.name for p in folder.iterdir()] == [f"{SID}.toml"]
        assert 'purpose = "通り道"  # 控え' in out.read_text("utf-8")
        got = meta.load_meta(out)
        assert meta.validate_meta(got, SID) == []
        assert (got["schema"], got["experiment"], got["label"]) == (2, "exp01", "t")
        assert [d["name"] for d in got["devices"]] == ["N1", "N2", "N3"]
        assert {d["firmware_rev"] for d in got["devices"]} == {"1230-abcdef0"}
        assert sorted(f["node"] for f in got["files"]) == [1, 2, 3]
        assert got["time"]["duration_sec"] == pytest.approx(30, abs=0.1)
        assert got["segments"][0]["end_sec"] == got["time"]["duration_sec"]
        by_name = {f["name"]: f for f in got["files"]}
        for p in paths:
            f = by_name[io.recording_name(p)]
            assert f["sha256"] == hashlib.sha256(p.read_bytes()).hexdigest()
            assert f["rows"] == sum(x.startswith("CSI,") for x in p.read_text("ascii").splitlines())
    assert meta.check_dirs(tmp_path / "raw", tmp_path / "meta0").missing == []
    assert len(meta.check_dirs(tmp_path / "raw", tmp_path).missing) == 3


def test_later_file_extends_the_time(tmp_path: Path) -> None:
    """続きのファイルを足すと記録時間が延びる。人が直した区間には触れない."""
    first = record(tmp_path / "a")[0]
    later = record(tmp_path / "b", start="2027-01-15T14:01:00.000+09:00")[0]
    later = later.rename(later.with_name(later.name.replace("S0001", "S0002")))
    for edited in (False, True):
        folder = tmp_path / f"meta{edited}"
        out = meta.write_draft(first, folder)
        if edited:
            out.write_text(re.sub(r"end_sec = .*", "end_sec = 12.0", out.read_text("utf-8")),
                           encoding="utf-8")
        meta.write_draft(later, folder)
        got = meta.load_meta(out)
        assert got["time"]["duration_sec"] == pytest.approx(90, abs=0.1)
        assert got["segments"][0]["end_sec"] == pytest.approx(12 if edited else 90, abs=0.1)


def test_damaged_meta_is_left_alone(tmp_path: Path) -> None:
    """読めないメタデータには足さない（理由を出し、中身を変えない）."""
    paths = record(tmp_path / "raw")
    out = meta.write_draft(paths[0], tmp_path / "meta")
    for text in ("schema = 2\nx", "schema = 1\n", "schema = 2\n"):
        out.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match="足せません"):
            meta.write_draft(paths[1], tmp_path / "meta")
        assert out.read_text("utf-8") == text


def test_merge_uses_a_layout_added_later(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    """記録の後に配置を足し、直しても、元の記録と CSI の行は変わらない."""
    paths = record(lab.raw)
    before = [p.read_bytes() for p in paths]
    assert lab.run("merge", SID) == 0
    assert "配置: 分からない" in capsys.readouterr().out
    table = lab.out / f"{SID}.merged.parquet"
    assert merge.load_layout(table) is None
    csi = merge.load_path(table, 1, 2).csi
    assert lab.run("place", "new", "--sid", SID, "--no-ask", "--room", "room-A",
                   "--node", "N1=0,0,1", "--node", "N2=3,0,1", "--node", "N3=3,4,1,90") == 0
    assert lab.run("merge", SID) == 0
    out = capsys.readouterr().out
    assert "配置: L01（記録の始まりの時刻から）" in out and "距離 5.00 m" in out
    path = lab.layouts / "L01.toml"
    path.write_text(path.read_text("utf-8").replace("x_m = 3.0", "x_m = 6.0", 1), "utf-8")
    assert lab.run("merge", SID) == 0
    assert "距離 6.00 m" in capsys.readouterr().out
    import pyarrow.parquet as pq

    rows = pq.read_table(table, columns=["tx", "rx", "distance_m"]).to_pylist()
    assert {r["distance_m"] for r in rows if {r["tx"], r["rx"]} == {1, 2}} == {6.0}
    found = merge.load_layout(table)
    assert found is not None and found["nodes"][3]["yaw_deg"] == 90
    assert (merge.load_path(table, 1, 2).csi == csi).all()
    assert [p.read_bytes() for p in paths] == before


def test_moved_board_gets_a_new_layout(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    """動かした後の配置は、後の記録にだけ当たる。place set で直せて、auto で戻せる."""
    later = "0000aaaa"
    record(lab.raw)
    record(lab.raw, later, "2027-01-15T15:00:00.000+09:00")
    layout.save(some_layout(), lab.layouts)
    assert lab.run("place", "new", "--from", "L01", "--sid", later, "--no-ask",
                   "--node", "N2=1,0,1") == 0
    assert layout.load(lab.layouts / "L02.toml").nodes[3] == some_layout().nodes[3]
    for sid, name in ((SID, "L01"), (later, "L02")):
        assert lab.run("merge", sid) == 0
        assert f"配置: {name}" in capsys.readouterr().out
    assert lab.run("place", "set", SID, "L02") == 0
    assert len(meta.load_meta(lab.meta / f"{SID}.toml")["files"]) == 3
    assert lab.run("merge", SID) == 0
    assert "配置: L02（メタデータで指定）" in capsys.readouterr().out
    assert lab.run("place", "set", SID, "auto") == 0 and lab.run("merge", SID) == 0
    assert "配置: L01" in capsys.readouterr().out
    assert lab.run("place", "set", SID, "L09") == 1
    assert lab.run("place", "show") == 0 and "L02" in capsys.readouterr().out


@pytest.mark.parametrize(("level", "power", "warned"), [
    (-40, 19.5, False), (-42, 19.5, False), (-44, 19.5, True), (-44, 8.0, False)])
def test_shift_is_told_only_when_comparable(lab: Lab, capsys: pytest.CaptureFixture[str],
                                            level: int, power: float, warned: bool) -> None:
    """同じ配置・同じ送信出力の記録と 3 dB 以上違うときだけ知らせる."""
    layout.save(some_layout(), lab.layouts)
    record(lab.raw)
    assert lab.run("merge", SID) == 0
    record(lab.raw, "0000aaaa", "2027-01-15T15:00:00.000+09:00", level, power)
    capsys.readouterr()
    assert lab.run("merge", "0000aaaa") == 0
    out = capsys.readouterr().out
    assert ("N2 → N1: -44.0 dBm（ほかの 1 本の中央値 -40.0 dBm）" in out) == warned
    assert ("注意: 同じ配置" in out) == warned


def test_place_new_asks_each_board(lab: Lab, monkeypatch: pytest.MonkeyPatch) -> None:
    """順に尋ねる。空の Enter は前の値・- は分からない・数でなければ聞き直す."""
    record(lab.raw)
    answers = iter(["room-A", "", *["window", "1.2", "x", "3.4", "0.7", "90", "机"],
                    *["", "-", "", "", "", ""], *["", "0", "0", "0", "", ""]])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    args = cli.build_parser().parse_args(["place", "new", "--sid", SID, "--dir", str(lab.raw),
                                          "--layouts", str(lab.layouts)])
    assert place.cmd_new(args, lambda _: next(answers)) == 0
    got = layout.load(lab.layouts / "L01.toml")
    assert got.nodes[1] == layout.Place(1, 1.2, 3.4, 0.7, 90.0, "window", "机")
    assert got.nodes[2].xyz is None and got.nodes[3].xyz == (0, 0, 0)
    assert got.room == "room-A" and got.origin == "unknown"
    assert at(START) - timedelta(seconds=10) < got.valid_from < at(START)


@pytest.mark.parametrize(("args", "word"), [
    (["--sid", "0000bbbb"], "記録がありません"), (["--from", "L09"], "L09"),
    (["--from", "L01"], "--moved"), (["--sid", SID, "--node", "N9=0,0,0"], "いない機番号"),
    (["--sid", SID, "--node", "N1=0,0"], "の形"), (["--sid", SID, "--node", "N1=0,0,x"], "数か"),
    (["--sid", SID, "--valid-from", "きのう"], "--valid-from")])
def test_place_new_refuses(lab: Lab, capsys: pytest.CaptureFixture[str], args: list[str],
                           word: str) -> None:
    """決められないときは、理由を出して何も書かない."""
    record(lab.raw)
    layout.save(some_layout(), lab.layouts)
    assert lab.run("place", "new", "--no-ask", *args) == 1
    assert word in capsys.readouterr().err
    assert [p.name for p in lab.layouts.iterdir()] == ["L01.toml"]


def test_unknown_start_needs_a_choice(lab: Lab, capsys: pytest.CaptureFixture[str]) -> None:
    """日時の無い記録には、配置を推測で当てない."""
    record(lab.raw, start=None)
    layout.save(some_layout(), lab.layouts)
    assert lab.run("merge", SID) == 0
    assert "日時が分からない" in capsys.readouterr().out
    assert lab.run("place", "new", "--sid", SID, "--no-ask") == 1
    assert "--valid-from" in capsys.readouterr().err
    assert lab.run("place", "set", SID, "L01") == 0 and lab.run("merge", SID) == 0
    assert "配置: L01（メタデータで指定）" in capsys.readouterr().out


def test_scan_reads_the_file(tmp_path: Path) -> None:
    """1 台分のファイルから、機・時間・行数を読む。グループの記録でなければ断る."""
    info = sessions.scan(record(tmp_path)[1])
    assert (info.sid, info.gid, info.node, info.channel) == (SID, GID, 2, 11)
    assert info.duration_sec == pytest.approx(30, abs=0.1) and set(info.macs) == {1, 2, 3}
    packed = rawzst.compress_verified(tmp_path / f"{info.name}.csv", 3)
    (tmp_path / f"{info.name}.csv").unlink()
    assert sessions.scan(packed) == info  # 圧縮しても、行数もハッシュも同じ
    other = tmp_path / "x.csv"
    other.write_text("# x\n", encoding="ascii")
    with pytest.raises(ValueError, match="グループの記録"):
        sessions.scan(other)
