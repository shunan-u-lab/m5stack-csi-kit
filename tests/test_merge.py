"""merge（全機の記録を 1 つにまとめ、帳簿を照合する）を、答えの分かっている模擬の記録で確かめる."""

from __future__ import annotations

import zlib
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest

from csikit import cli, io, merge

SID = "7f3a91c2"
PERIOD_US = 10_000  # 100 Hz
START_US = 5_000_000  # 記録を始める時刻（真の時刻）[us]
STOP_US = 35_000_000
ROUND0 = 7001  # 真の時刻 0 の一巡の番号
UNIX_MS = 1_800_000_000_000  # 真の時刻 0 の日時 [ms]


def mac(node: int) -> str:
    """ダミーの MAC."""
    return f"0200000000{node:02x}"


@dataclass
class Sim:
    """1 台分の模擬の記録を作る。時刻は真の時刻 [us] で渡し、この機の時計に直して書く."""

    node: int
    offset: int
    ppm: float
    nodes: int = 3
    boot: int = 100
    lines: list[str] = field(default_factory=list)
    events: list[tuple[float, str]] = field(default_factory=list)
    heard: dict[tuple[int, int], set[int]] = field(default_factory=dict)
    rows: int = 0
    v4: bool = False  # 一巡の番号のある形（format=4）で書く

    def clock(self, t: float) -> int:
        """この機の受信時刻（32 bit で一周する）."""
        return round(t * (1 + self.ppm * 1e-6) + self.offset) % 2**32

    def at(self, t: float, line: str) -> None:
        """時刻 t の行を足す."""
        self.events.append((t, line))

    def csi(self, t: float, tx: int, seq: int) -> None:
        """CSI の 1 行."""
        raw = bytes((seq + tx + k) % 256 for k in range(128))
        extra = f"{self.boot},{ROUND0 + int(t) // PERIOD_US}," if self.v4 else ""
        body = (f"CSI,{self.clock(t)},{mac(tx)},{seq},{extra}-40,-96,11,0,1,0,0,0,0,0,htltf,128,"
                f"{raw.hex()}")
        self.at(t, f"{body}*{zlib.crc32(body.encode()):08x}")
        self.rows += 1

    def ledger(self, t: float, of: Sim | None = None, **over: int) -> None:
        """帳簿の行（of を渡すと、その機の控え）."""
        who = of or self
        v = {"tx_seq": int(t // PERIOD_US) + 1, "tx_fail": 0, "rows": who.rows, "rows_lost": 0,
             "skipped": 0, "dropped": 0, **over}
        heard = ",".join(f"{n}:{sum(len(s) for k, s in who.heard.items() if k[0] == n)}"
                         for n in range(1, self.nodes + 1) if n != who.node)
        self.at(t, f"# ledger node={who.node} via={'air' if of else 'self'} boot={who.boot} "
                   f"rx_us={self.clock(t)} {' '.join(f'{k}={x}' for k, x in v.items())} "
                   f"heard={heard}")

    def session(self, t: float, source: str) -> None:
        """見出し."""
        for n in range(1, self.nodes + 1):
            if n != self.node:
                self.at(t, f"# tx id={n} mac={mac(n)} name=N{n}")
        self.at(t, f"# mesh session sid={SID} gid=41d7 node={self.node} mac={mac(self.node)} "
                   f"boot={self.boot} epoch=1 started_by=1 source={source} usb_step=1 sd_step=1")

    def ticket(self, t: float, kind: str, by: int = 1) -> None:
        """開始・停止の合図."""
        self.at(t, f"# ticket kind={kind} epoch=1 sid={SID} by={by} rx_us={self.clock(t)}")

    def lists(self, t: float) -> None:
        """受信・送信の一覧を書き、空にする."""
        for (n, boot), seqs in self.heard.items():
            name = "txlist" if n == self.node else "rxlist"
            for base in sorted({s - s % 128 for s in seqs}):
                bits = sum(1 << (s - base) for s in seqs if base <= s < base + 128)
                self.at(t, f"# {name} node={n} boot={boot} base={base} "
                           f"bits={bits.to_bytes(16, 'little').hex()}")
        self.heard = {}

    def save(self, folder: Path, part: int = 1, keep: slice = slice(None)) -> Path:
        """時刻の順に並べて書く."""
        self.events.sort(key=lambda e: e[0])
        path = folder / f"20270115-140000-t-{SID}-N{self.node:02d}-S{part:04d}.csv"
        path.write_text("\n".join(x for _, x in self.events[keep]) + "\n", encoding="ascii")
        self.events = []
        return path


@dataclass
class Plan:
    """どの連番をどう失うか。(送った機, 受けた機) → 連番."""

    missed: dict[tuple[int, int], set[int]] = field(default_factory=dict)
    lost: dict[tuple[int, int], set[int]] = field(default_factory=dict)
    unsent: dict[int, set[int]] = field(default_factory=dict)
    dropped: dict[int, int] = field(default_factory=dict)  # 受けた機 → 計数で説明できる分
    stop: dict[int, int] = field(default_factory=dict)  # 受けた機 → 停止が届いた時刻 [us]
    away: dict[int, tuple[int, int]] = field(default_factory=dict)  # 機 → 圏外にいた間 [us]
    v4: bool = False
    step: int = 1  # 保存を省く段（v4 のとき。一巡の番号で決める）
    drift: dict[int, int] = field(default_factory=dict)  # 機 → 基板の共通の時計のずれ [us]


def sent_at(plan: Plan, tx: int, seq: int) -> int:
    """送った時刻 [us]。圏外の間は送らず、連番も進めない."""
    t = seq * PERIOD_US + tx * 3000 + 1
    a, b = plan.away.get(tx, (0, 0))
    return t + b - a if b and t >= a else t


def next_seq(plan: Plan, tx: int, t: int) -> int:
    """時刻 t の次に送る連番."""
    return next(q for q in range(t // PERIOD_US + 2) if sent_at(plan, tx, q) > t)


def make(plan: Plan | None = None, nodes: int = 3) -> dict[int, Sim]:
    """全機が 100 Hz で送り合う 30 秒の記録."""
    plan = plan or Plan()
    sims = {n: Sim(n, offset=n * 1_234_567_890, ppm=3.0 * n - 6, nodes=nodes, v4=plan.v4)
            for n in range(1, nodes + 1)}
    for me in sims.values():
        stop = plan.stop.get(me.node, STOP_US)
        me.session(START_US - 500_000, "start")
        me.ticket(START_US, "start")
        me.ledger(START_US)
        for tx in sims:
            for seq in range(START_US // PERIOD_US, stop // PERIOD_US):
                t = sent_at(plan, tx, seq)
                a, b = plan.away.get(me.node, (0, 0))
                if t >= stop or a <= t < b:
                    continue
                if seq in plan.unsent.get(tx, ()):
                    continue
                if tx != me.node and seq in plan.missed.get((tx, me.node), ()):
                    continue
                me.heard.setdefault((tx, 100), set()).add(seq)
                if plan.v4 and (ROUND0 + t // PERIOD_US) % plan.step:
                    continue
                if tx != me.node and seq not in plan.lost.get((tx, me.node), ()):
                    me.csi(t, tx, seq)
        for s in range(START_US // 1_000_000 + 1, stop // 1_000_000 + 1):
            t = s * 1_000_000 - 1
            me.at(t, f"# clock rx_us={me.clock(t)} unix_ms={UNIX_MS + round(t / 1000)} source=ntp")
            if plan.v4:
                mesh = ROUND0 * PERIOD_US + t + plan.drift.get(me.node, 0)
                me.at(t, f"# sync clock=0a0b0c01 mesh_us={mesh} rx_us={me.clock(t)} locked=1")
            me.ledger(t, dropped=plan.dropped.get(me.node, 0), tx_seq=next_seq(plan, me.node, t))
        me.lists(stop + 1)
        me.ticket(stop + 2, "stop")
        me.at(stop + 3_000_000, f"# sd stop name=x source=group rows={me.rows} rows_lost=0")
    for me in sims.values():
        for other in sims.values():
            if other is not me:
                me.ledger(STOP_US + 2_000_000, of=other, tx_seq=next_seq(plan, other.node, STOP_US))
    return sims


def run(folder: Path) -> merge.Merged:
    """フォルダの記録をまとめる."""
    return merge.merge(merge.choose(merge.find(folder)[SID]), SID)


def route(m: merge.Merged, tx: int, rx: int) -> merge.Route:
    """1 つの経路."""
    return next(p for p in m.paths if (p.tx, p.rx) == (tx, rx))


def test_clocks_agree_and_every_number_is_classified(tmp_path: Path) -> None:
    """進み方の違う 3 台の時計が揃い、連番がすべて決めたとおりに分かれる."""
    plan = Plan(missed={(1, 2): set(range(700, 720)), (3, 1): {900, 901}},
                lost={(1, 3): {1000, 1001}}, unsent={2: {1500, 1501, 1502}}, dropped={3: 2})
    for sim in make(plan).values():
        sim.save(tmp_path)
    m = run(tmp_path)
    assert [x.method for x in m.timeline.links] == ["packets"] * 2
    assert all(x.max_us < 2 for x in m.timeline.links)
    assert m.length_sec == pytest.approx(30, abs=0.01) and not m.missing
    assert m.start is not None and m.start.timestamp() * 1000 == pytest.approx(
        UNIX_MS + START_US / 1000, abs=2)
    assert route(m, 1, 2).missed == 20 and route(m, 3, 1).missed == 2
    assert route(m, 1, 3).lost == 2
    assert [route(m, 2, rx).not_sent for rx in (1, 3)] == [3, 3]
    assert route(m, 2, 1).missed == 0 and route(m, 2, 1).tx_known
    for p in m.paths:
        assert p.total == pytest.approx(3000 - 20, abs=2) and p.cut == p.conflict == 0
    assert m.unexplained == 0


def test_loss_is_shown_per_period(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """欠けが増えた時間帯が分かり、短い記録では出さない."""
    for sim in make(Plan(missed={(1, 2): set(range(1700, 1800))})).values():  # 始まりから 12〜13 秒
        sim.save(tmp_path)
    m = run(tmp_path)
    assert not any("移り変わり" in x for x in merge.report(m))
    monkeypatch.setattr(merge, "TREND_US", 10 * merge.US_PER_SEC)
    m = run(tmp_path)
    parts = merge.trend_of(route(m, 1, 2), m.length_sec)
    assert [p[2] for p in parts] == [0, pytest.approx(0.1, abs=0.001), 0]
    assert parts[-1][:2] == (20, m.length_sec)
    text = list(merge.report(m))
    assert "  N1 → N2: 0.0%  10.0%  0.0%" in text
    assert sum(due for _, due in route(m, 1, 2).trend.values()) == route(m, 1, 2).total


def test_short_tail_joins_the_last_period() -> None:
    """最後の半端は、区切りの半分より短ければ 1 つ前に含め、記録の無い区切りは None."""
    p = merge.Route(1, 2, trend={0: (10, 100), 2: (0, 90), 3: (9, 10)})
    assert merge.trend_of(p, 1900.0) == [(0, 600, 0.1), (600, 1200, None), (1200, 1900.0, 0.09)]


def test_loss_without_counter_is_unexplained(tmp_path: Path) -> None:
    """計数に無い、失った行は説明のつかない差になる."""
    for sim in make(Plan(lost={(1, 3): {1000, 1001}})).values():
        sim.save(tmp_path)
    m = run(tmp_path)
    assert m.unexplained == 2 and "説明のつかない差: 2" in list(merge.report(m))


def test_table_is_in_common_time(tmp_path: Path) -> None:
    """表は時刻の順で、同じ電波の 2 行の時刻が揃い、CSI は元の記録と同じ値."""
    sims = make()
    paths = {n: s.save(tmp_path) for n, s in sims.items()}
    m = run(tmp_path)
    out = tmp_path / "x.merged.parquet"
    assert merge.save(m, out) == sum(s.rows for s in sims.values())
    a, b = merge.load_path(out, tx=1, rx=2), merge.load_path(out, tx=1, rx=3)
    assert np.array_equal(a.seq, b.seq) and np.abs(a.time_sec - b.time_sec).max() < 3e-6
    want = io.load_rx_csv(paths[2], tx=mac(1))
    assert np.array_equal(a.csi, want.csi) and np.array_equal(a.seq, want.seq)
    assert np.array_equal(a.subcarrier_index, want.subcarrier_index)
    with pytest.raises(ValueError, match="行がありません"):
        merge.load_path(out, tx=2, rx=2)
    with pytest.raises(FileNotFoundError):
        merge.load_path(tmp_path / "none.parquet", tx=1, rx=2)


def test_row_crossing_the_stop_is_not_missing(tmp_path: Path) -> None:
    """停止の合図と入れ違いに書かれた 1 行は、ファイルに無い行に数えない."""
    sims = make()
    sims[2].csi(STOP_US + 3, 1, 3500)
    sims[2].events = [(t, x.replace(f"rows={sims[2].rows - 1} ", f"rows={sims[2].rows} ")
                       if x.startswith("# sd stop") else x) for t, x in sims[2].events]
    for sim in sims.values():
        sim.save(tmp_path)
    m = run(tmp_path)
    node = next(n for n in m.nodes if n.node == 2)
    assert (node.outside, node.short_rows, m.unexplained) == (1, 0, 0)


def test_rounds_are_counted_and_saved(tmp_path: Path) -> None:
    """一巡の番号で、全経路が揃った数・1 発も無い機・基板の時計のずれを数え、表にも残す."""
    plan = Plan(missed={(1, 2): set(range(700, 720)), (3, 1): {900}, (3, 2): {900}},
                v4=True, drift={2: 300})
    for sim in make(plan).values():
        sim.save(tmp_path)
    m = run(tmp_path)
    assert m.rounds is not None and m.unexplained == 0 and m.mesh_clocks == 1
    assert (m.rounds.total - m.rounds.full, m.rounds.paths, m.rounds.twice) == (21, 6, 0)
    assert m.rounds.silent == {1: 0, 2: 0, 3: 1}
    assert m.drift_us is not None and m.drift_us[1] == pytest.approx(300, abs=3)
    out = tmp_path / "x.merged.parquet"
    merge.save(m, out)
    t = pq.read_table(out, columns=["round", "tx", "seq", "tx_boot"]).to_pydict()
    assert all(r == ROUND0 + s for r, s in zip(t["round"], t["seq"], strict=True))
    assert set(t["tx_boot"]) == {100}
    assert any("全 6 経路が揃った" in x for x in merge.report(m))


def with_slots(slots: dict[int, str], folder: Path) -> merge.Merged:
    """見出しに送り方を足した記録をまとめる."""
    for n, sim in make(Plan(v4=True)).items():
        sim.events = [(t, f"{x} slot={slots[n]}" if x.startswith("# mesh session") else x)
                      for t, x in sim.events]
        sim.save(folder)
    return run(folder)


def test_slot_mode_and_turn_times_are_reported(tmp_path: Path) -> None:
    """送り方と、一巡の中で届いた時刻を報告に出す."""
    m = with_slots({1: "on", 2: "on", 3: "on"}, tmp_path)
    assert m.phases == {n: pytest.approx(n * 3000, abs=5) for n in (1, 2, 3)}
    text = list(merge.report(m))
    assert "送り方: 順番" in text
    assert any("N1 3.0 ms・N2 6.0 ms・N3 9.0 ms" in x for x in text)


def test_mixed_slot_modes_are_warned(tmp_path: Path) -> None:
    """機ごとに送り方が違えば警告し、見出しに無い記録では何も出さない."""
    m = with_slots({1: "off", 2: "on", 3: "off"}, tmp_path)
    assert any("送り方が揃っていない: N1 自由・N2 順番・N3 自由" in x for x in merge.report(m))
    for log in m.logs.values():
        log.slots = set()
    assert not any("送り方" in x for x in merge.report(m))


def test_silent_node_is_left_out_of_rounds(tmp_path: Path) -> None:
    """受けるだけの機があっても、送った機の経路だけで一巡の揃い方を数える."""
    for sim in make(Plan(v4=True, unsent={3: set(range(4000))})).values():
        sim.save(tmp_path)
    m = run(tmp_path)
    assert m.rounds is not None and m.rounds.paths == 4 and m.rounds.full == m.rounds.total
    assert set(m.rounds.silent) == {1, 2}


def test_rows_are_skipped_by_round(tmp_path: Path) -> None:
    """1/2 に省いた記録でも、残した一巡には全経路が揃い、省いた分は失った行に数えない."""
    sims = make(Plan(v4=True, step=2, lost={(1, 3): {1001}}, dropped={3: 1}))
    for sim in sims.values():
        sim.events = [(t, x.replace("sd_step=1", "sd_step=2")) for t, x in sim.events]
        sim.save(tmp_path)
    m = run(tmp_path)
    assert m.rounds is not None and m.rounds.total - m.rounds.full == 1 and m.unexplained == 0
    assert route(m, 1, 3).lost == 1
    assert route(m, 1, 2).skipped == pytest.approx(route(m, 1, 2).stored, abs=1)


def test_late_stop_is_trimmed(tmp_path: Path) -> None:
    """停止が 2 秒遅れて届いた機の余分な行は、表に入れない."""
    sims = make(Plan(stop={3: STOP_US + 2_000_000}))
    for sim in sims.values():
        sim.save(tmp_path)
    m = run(tmp_path)
    assert [n.after_stop for n in m.nodes] == [0, 0, 400] and m.unexplained == 0
    assert merge.save(m, tmp_path / "x.parquet") == sum(s.rows for s in sims.values()) - 400


def test_out_of_range_is_reported_with_its_time(tmp_path: Path) -> None:
    """圏外の 5 秒間が、受ける側では「届かない」、送る側では「止まっていた」と出る."""
    for sim in make(Plan(away={3: (15_000_000, 20_000_000)})).values():
        sim.save(tmp_path)
    m = run(tmp_path)
    for p, why in ((route(m, 1, 3), "届かない"), (route(m, 3, 1), "送る側が止まっていた")):
        assert [q[0] for q in p.quiet] == [why]
        lo, hi = ((x - m.origin) / 1e6 for x in p.quiet[0][1:])
        assert (lo, hi) == (pytest.approx(10, abs=0.03), pytest.approx(15, abs=0.03))
    assert route(m, 1, 3).missed == pytest.approx(500, abs=1)
    assert route(m, 3, 1).missed == 0 and route(m, 3, 1).total == pytest.approx(2480, abs=2)
    assert not route(m, 1, 2).quiet and m.unexplained == 0


def test_node_without_file_is_reported_from_copies(tmp_path: Path) -> None:
    """ファイルの無い機は、他の機の控えから行数を出す。送った側が無くても経路は数えられる."""
    sims = make()
    for n in (1, 2):
        sims[n].save(tmp_path)
    m = run(tmp_path)
    assert [(x.node, x.rows) for x in m.missing] == [(3, sims[3].rows)]
    assert not route(m, 3, 1).tx_known and route(m, 3, 1).stored > 2900
    assert m.unexplained == 0 and any("N3: ファイルが無い" in x for x in merge.report(m))


def test_missing_middle_file_is_a_hole(tmp_path: Path) -> None:
    """1 時間ごとに切り替えたファイルの 1 本が無ければ、その間と行数を出す."""
    sims = make()
    sims[1].save(tmp_path)
    sims[2].save(tmp_path)
    me = sims[3]
    me.events.sort(key=lambda e: e[0])
    everything = me.events
    lo, hi = START_US + 10_000_000, START_US + 20_000_000
    # 一覧も、書かれた時刻のファイルに入る。ここでは無いファイルの分の区切りを除く
    first, last = lo // PERIOD_US, hi // PERIOD_US
    everything = [e for e in everything if "list node=" not in e[1]
                  or not first - 128 < int(e[1].split("base=")[1].split()[0]) < last]
    me.events = [e for e in everything if e[0] < lo]
    me.save(tmp_path, 1)
    me.session(hi, "rotate")
    me.events += [e for e in everything if e[0] >= hi]
    me.save(tmp_path, 3)
    m = run(tmp_path)
    n3 = m.nodes[2]
    assert [g[0] for g in n3.gaps] == [merge.CAUSES["hole"]]
    assert n3.gaps[0][2] - n3.gaps[0][1] == pytest.approx(10, abs=0.1)
    assert n3.short_rows == pytest.approx(2000, abs=4) and n3.short_why == merge.CAUSES["hole"]
    assert route(m, 1, 3).gaps[merge.CAUSES["hole"]] == pytest.approx(1000 - 20, abs=2)
    assert route(m, 1, 3).missed == 0 and m.unexplained == 0


def test_two_nodes_are_aligned_by_ticket(tmp_path: Path) -> None:
    """2 台だけでは同じ電波を 2 機が受けないので、開始の合図で大まかに合わせる."""
    for sim in make(nodes=2).values():
        sim.save(tmp_path)
    m = run(tmp_path)
    assert [x.method for x in m.timeline.links] == ["ticket"]
    assert route(m, 1, 2).missed == 0 and m.unexplained == 0


def test_sd_is_preferred_and_usb_is_used_alone(tmp_path: Path) -> None:
    """同じ機の記録が両方あれば SD を使い、USB しか無ければ USB を使う."""
    sims = make()
    for sim in sims.values():
        sim.save(tmp_path)
    usb = tmp_path / "20270115-135959-usb.csv"
    src = next(tmp_path.glob("*-N03-*"))
    usb.write_text("# capture start=2027-01-15T14:00:00 port=p0\n" + src.read_text("ascii"),
                   encoding="ascii")
    nodes = merge.find(tmp_path)[SID]
    assert merge.choose(nodes)[3] == [src]
    src.unlink()
    m = run(tmp_path)
    assert m.nodes[2].where == "usb" and m.unexplained == 0


def test_cli_lists_and_merges(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """番号を省くと一覧、付けると表と報告を書く。無い番号は理由を出して 1."""
    for sim in make().values():
        sim.save(tmp_path)
    args = ["merge", "--dir", str(tmp_path), "--out", str(tmp_path / "out")]
    assert cli.main(args) == 0 and f"{SID}  N1・N2・N3" in capsys.readouterr().out
    assert cli.main([*args, SID]) == 0
    assert (tmp_path / "out" / f"{SID}.merged.parquet").exists()
    assert "差: 0" in (tmp_path / "out" / f"{SID}.merged.txt").read_text("utf-8")
    assert cli.main([*args, "00000000"]) == 1 and "ありません" in capsys.readouterr().err
