"""scripts/compare_slots.py のテスト（実機を使わない部分）."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from csikit import control, merge, ports

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "compare_slots.py"


def load_script() -> ModuleType:
    """scripts/ はパッケージではないので、ファイルから読み込む."""
    spec = importlib.util.spec_from_file_location("compare_slots", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["compare_slots"] = module
    spec.loader.exec_module(module)
    return module


cs = load_script()


def row(block: int, mode: str, loss: float, valid: bool = True) -> dict[str, str]:
    """結果の 1 行."""
    return {**dict.fromkeys(cs.FIELDS, ""), "block": str(block), "mode": mode, "sid": "7f3a91c2",
            "valid": "1" if valid else "0", "loss_pct": str(loss), "full_pct": "90", "twice": "0",
            "unexplained": "0", "drift_max_ms": "0.1", "min_gap_ms": "3.3"}


def test_every_mode_takes_every_position() -> None:
    """どのセットにも 3 通りあり、初めの 3 セットで順番の偏りが無い."""
    trials = cs.schedule(8)
    blocks = [[t.mode for t in trials if t.block == b] for b in range(8)]
    assert len(trials) == 24 and all(set(b) == set(cs.MODES) for b in blocks)
    assert all(len({b[i] for b in blocks[:3]}) == 3 for i in range(3))


def test_resume_skips_only_valid_results(tmp_path: Path) -> None:
    """使える結果のある回だけを飛ばし、条件が崩れた回はやり直す."""
    path = tmp_path / cs.RESULTS
    cs.append_result(path, row(0, "on", 3.0))
    cs.append_result(path, row(0, "off", 9.0, valid=False))
    left = cs.pending(cs.schedule(1), cs.read_results(path))
    assert [t.mode for t in left] == ["off", "same"]


@pytest.mark.parametrize(("extra", "want"), [(0.2, "既定のまま"), (2.0, "条件を満たさない")])
def test_verdict_uses_the_upper_limit(extra: float, want: str) -> None:
    """判定は、セットごとの差の 95 % 区間の上限で行う（使えない回は数えない）."""
    rows = [row(b, "off", 3.0 + b) for b in range(4)]
    rows += [row(b, "on", 3.0 + b + extra + 0.1 * (b % 2)) for b in range(4)]
    rows.append(row(4, "on", 99.0, valid=False))
    n, mean, lo, hi = cs.paired(rows, "on", "off")
    assert n == 4 and mean == pytest.approx(extra + 0.05) and lo < mean < hi
    text = "\n".join(cs.summary(rows))
    assert want in text and "使わなかった回: 1" in text


def test_gap_wraps_around_the_round() -> None:
    """一巡の境目をまたいで近い 2 機も、近いと数える."""
    assert cs.min_gap_us({1: 100.0, 2: 5000.0, 3: 9800.0}) == pytest.approx(300)


def test_loss_leaves_out_what_was_not_sent() -> None:
    """送っていない分・途切れていた分は、届かない割合に入れない."""
    p = merge.Route(1, 2, stored=90, missed=10, not_sent=50, gaps={"再起動": 100})
    assert cs.loss_pct(p) == pytest.approx(10)


def test_refused_mode_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """断られたら（配布用のビルドに same など）、理由を出して止める."""
    monkeypatch.setattr(control, "send",
                        lambda b, c: control.Reply(False, {"reason": "bad_arg"}))
    board = ports.Board("p", 921600, "node", "020000000001", "000000000000", True, "x", "", node=1)
    with pytest.raises(cs.CompareError, match="bad_arg.*試験用"):
        cs.set_mode([board], "same")
