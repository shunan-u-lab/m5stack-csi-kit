r"""まとめた表から、経路ごとの「動きの大きさ」を出して並べる（9 章）.

    uv run python examples/tutorial/mesh_routes.py data/processed/<sid>.merged.parquet
    uv run python examples/tutorial/mesh_routes.py data/processed/<sid>.merged.parquet \
        --route N1-N2 --save route.png

動きの大きさの決め方は 6 章の ``compare_motion.py`` と同じ。
経路 N1-N2 は「N1 が送り、N2 が受けた分」。
まとめた表の時刻は全機で 1 つの時計なので、経路どうしの線をそのまま重ねて比べられる。

失敗時の挙動: 表を読めない・その経路の行が無い・記録が短すぎるときは、
理由を出して終了コード 1。
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 同じフォルダの compare_motion を読む
import compare_motion  # noqa: E402

from csikit import merge  # noqa: E402

MIN_ROWS = 10  # 1 区切り（1 秒）にこれより少ない行しか無ければ、その秒は出さない


def parse_route(text: str) -> tuple[int, int]:
    """``N1-N2`` を（送った機, 受けた機）にする.

    Raises:
        argparse.ArgumentTypeError: 形が違う。
    """
    found = re.fullmatch(r"[Nn]?(\d+)-[Nn]?(\d+)", text)
    if found is None:
        raise argparse.ArgumentTypeError(f"{text} は N1-N2 の形ではありません")
    return int(found[1]), int(found[2])


def routes_in(path: Path) -> list[tuple[int, int]]:
    """表にある経路（送った機, 受けた機）の一覧."""
    table = pq.read_table(path, columns=["tx", "rx"]).group_by(["tx", "rx"]).aggregate([])
    return sorted((int(r["tx"]), int(r["rx"])) for r in table.to_pylist())


def motion(path: Path, tx: int, rx: int) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """1 つの経路の、1 秒ごとの時刻 [sec] と動きの大きさ（行が足りない秒は NaN）.

    Raises:
        ValueError: その経路の行が無い・記録が 1 秒より短い。
    """
    cap = merge.load_path(path, tx, rx)
    amplitude = np.abs(cap.csi[:, :, 0])
    shape = compare_motion.shape_of(amplitude[:, ~np.isnan(amplitude).any(axis=0)])
    second = np.floor(cap.time_sec / compare_motion.WINDOW_SEC).astype(np.int64)
    # 最初と最後の秒は途中からの分なので使わない
    times = np.arange(second[0] + 1, second[-1])
    if times.size == 0:
        raise ValueError(f"N{tx} → N{rx} の記録が短すぎて、1 秒ごとの値を出せません")
    index = np.full(times.size, np.nan)
    for i, k in enumerate(times):
        rows = shape[second == k]
        if len(rows) >= MIN_ROWS:
            index[i] = rows.std(axis=0).mean()
    return times * compare_motion.WINDOW_SEC, index


def main(argv: Sequence[str] | None = None) -> int:
    """経路ごとの動きの大きさを出し、頼まれれば図にする."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("table", type=Path, help="csikit merge が書いた .merged.parquet")
    parser.add_argument("--route", type=parse_route, metavar="N1-N2",
                        help="この経路だけ（N1 が送り、N2 が受けた分。既定: 全部）")
    parser.add_argument("--save", help="図をファイルに保存する（例: routes.png）")
    args = parser.parse_args(argv)
    try:
        routes = [args.route] if args.route else routes_in(args.table)
        series = {(tx, rx): motion(args.table, tx, rx) for tx, rx in routes}
    except (OSError, ValueError) as e:
        print(f"読めません: {e}", file=sys.stderr)
        return 1
    for (tx, rx), (times, index) in series.items():
        if np.isnan(index).all():
            print(f"N{tx} → N{rx}  行が少なすぎて、動きの大きさを出せません")
            continue
        top = int(np.nanargmax(index))
        print(f"N{tx} → N{rx}  動きの大きさ（1 秒ごと）: 中央値 {np.nanmedian(index):.3f}"
              f"  最大 {index[top]:.3f}（{times[top]:.0f} 秒）")
    if args.save:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        fig, ax = plt.subplots(figsize=(8, 3.5))
        for (tx, rx), (times, index) in series.items():
            ax.plot(times, index, label=f"N{tx} -> N{rx}")
        ax.set_xlabel("time [s]")
        ax.set_ylabel("motion index")
        ax.legend(ncols=2)
        fig.tight_layout()
        fig.savefig(args.save)
        print(f"図を保存しました: {args.save}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
